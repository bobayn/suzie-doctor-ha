"""Bounded repair of HA's deprecated template-weather option names."""
import asyncio
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path
import yaml

OPTIONS = {k + "_template": k for k in (
    "condition", "temperature", "humidity", "pressure", "wind_speed",
    "wind_bearing", "visibility", "attribution",
)}
REPAIR = "deprecated_weather_template_options"
LINE = re.compile(r"^- `configuration\.yaml:(\d+)`: `([a-z_]+)` → `([a-z_]+)`$")
LOCK = asyncio.Lock()

def digest(data):
    return hashlib.sha256(data).hexdigest()

def plan(text, repair):
    p = repair.get("translation_placeholders") or {}
    name = p.get("identifier", "")
    if not name.startswith("name: ") or not name[6:].strip():
        raise ValueError("Unsupported weather identity")
    name = name[6:]
    rows = {}
    for line in str(p.get("options") or "").splitlines():
        m = LINE.fullmatch(line.strip())
        if not m or OPTIONS.get(m[2]) != m[3] or m[2] in rows:
            raise ValueError("Repair does not describe an allowed configuration.yaml key rename")
        rows[m[2]] = (int(m[1]), m[3])
    if not rows:
        raise ValueError("No allowed option changes")
    # Compose, not load: preserve HA-specific tags and original text.
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    def pairs(node):
        if not isinstance(node, yaml.MappingNode):
            return {}
        if any(not isinstance(k, yaml.ScalarNode) for k, v in node.value):
            raise ValueError("Unsupported mapping key")
        out = {k.value: (k, v) for k, v in node.value}
        if len(out) != len(node.value):
            raise ValueError("Duplicate YAML key")
        return out
    template = pairs(root).get("template", (None, None))[1]
    if not isinstance(template, yaml.SequenceNode):
        raise ValueError("Expected modern template list in configuration.yaml")
    matches = []
    for block in template.value:
        weather = pairs(block).get("weather", (None, None))[1]
        if isinstance(weather, yaml.SequenceNode):
            for entry in weather.value:
                fields = pairs(entry)
                n = fields.get("name", (None, None))[1]
                if isinstance(n, yaml.ScalarNode) and n.value == name:
                    matches.append(fields)
    if len(matches) != 1:
        raise ValueError("Weather entity is not uniquely identified")
    fields = matches[0]
    unique_node = fields.get("unique_id", (None, None))[1]
    if not isinstance(unique_node, yaml.ScalarNode) or not unique_node.value.strip():
        raise ValueError("Weather migration requires stable unique_id")
    unique_id = unique_node.value
    edits = []
    for old, (line, new) in rows.items():
        if new in fields or old not in fields:
            raise ValueError("Legacy key missing or replacement already present")
        key, _ = fields[old]
        start, end = key.start_mark.index, key.end_mark.index
        if key.start_mark.line + 1 != line or text[start:end] != old:
            raise ValueError("Repair line no longer matches the YAML key")
        edits.append((start, end, new))
    if set(fields).intersection(OPTIONS) != set(rows):
        raise ValueError("Incomplete Repair option list")
    changed = text
    for start, end, new in sorted(edits, reverse=True):
        changed = changed[:start] + new + changed[end:]
    yaml.compose(changed, Loader=yaml.SafeLoader)
    return name, unique_id, changed, list(rows)

def atomic(path, data, mode, owner):
    fd, temp = tempfile.mkstemp(prefix=".suzie-weather-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchown(f.fileno(), *owner)
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        dfd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

async def repair_weather(ha, domain, issue_id, *, path=Path("/homeassistant/configuration.yaml"), backups=Path("/data/weather_template_backups")):
    if domain != "template" or not re.fullmatch(REPAIR + r"_[0-9a-f]{16}", issue_id):
        raise ValueError("Exact template weather Repair required")
    async with LOCK:
        issues = await ha.list_repairs()
        matches = [i for i in issues if i.get("domain")==domain and i.get("issue_id")==issue_id
                   and i.get("translation_key")==REPAIR and not i.get("ignored")]
        if len(matches) != 1:
            raise ValueError("Exact active Repair not found")
        if path.is_symlink() or not path.is_file():
            raise ValueError("configuration.yaml not a regular file")
        original = path.read_bytes()
        if len(original) > 2*1024*1024:
            raise ValueError("Configuration exceeds bounded size")
        name, unique_id, changed, keys = plan(original.decode("utf-8"), matches[0])
        new = changed.encode("utf-8")
        async def registry_matches(entity_id):
            entry = await ha.get_entity_registry_entry(entity_id)
            return isinstance(entry, dict) and entry.get("platform")=="template" and entry.get("unique_id")==unique_id
        before = []
        for state in await ha.get_states():
            eid = str(state.get("entity_id", ""))
            if eid.startswith("weather.") and await registry_matches(eid):
                before.append(state)
        if len(before)!=1 or before[0].get("state") in (None,"unknown","unavailable"):
            raise ValueError("Weather entity not uniquely healthy before migration")
        entity_id=before[0]["entity_id"]
        baseline = before[0].get("attributes") or {}
        async def check():
            result = await ha._request("POST", "/config/core/check_config", json={})
            if not isinstance(result,dict) or result.get("result")!="valid" or result.get("errors"):
                raise RuntimeError("HA configuration check did not return valid")
        await check()
        metadata = path.stat()
        mode = stat.S_IMODE(metadata.st_mode)
        owner = (metadata.st_uid, metadata.st_gid)
        backups.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = backups / (digest(original)+".yaml")
        if not backup.exists():
            with backup.open("xb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(original)
                f.flush()
                os.fsync(f.fileno())
        if backup.read_bytes()!=original or path.read_bytes()!=original:
            raise RuntimeError("Backup or concurrent configuration mismatch")
        wrote=False
        try:
            wrote=True
            atomic(path,new,mode,owner)
            await check()
            await ha.call_service("template","reload",{})
            for _ in range(12):
                state = [s for s in await ha.get_states() if s.get("entity_id")==entity_id]
                repairs=await ha.list_repairs()
                active=any(i.get("domain")==domain and i.get("issue_id")==issue_id for i in repairs)
                if (len(state)==1 and state[0].get("state") not in (None,"unknown","unavailable")
                        and await registry_matches(entity_id)
                        and all((state[0].get("attributes") or {}).get(k) is not None
                                for k in ("temperature","humidity","pressure","wind_speed","wind_bearing","visibility")
                                if baseline.get(k) is not None)
                        and not active and path.read_bytes()==new):
                    return {"ok":True,"entity_id":entity_id,"unique_id":unique_id,"renamed":keys,"backup_sha256":digest(original),"config_valid":True,"repair_absent":True}
                await asyncio.sleep(2)
            raise RuntimeError("Weather functional verification or Repair absence failed")
        except BaseException as exc:
            if wrote and path.read_bytes()==new:
                atomic(path,original,mode,owner)
                try:
                    await check()
                    await ha.call_service("template","reload",{})
                except Exception:
                    raise RuntimeError("Original YAML restored; reload/check failed; human review required") from exc
            elif wrote and path.read_bytes()!=original:
                raise RuntimeError("Concurrent edit detected; preserved current file; backup retained; human review required") from exc
            raise RuntimeError("Weather migration not verified; original YAML restored") from exc
