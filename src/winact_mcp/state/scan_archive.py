"""Opt-in, data-only history for scans in administrator-approved window regions."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
import time
from typing import Any

from pydantic import ValidationError

from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.state.scan_results import Scan

_KEY = re.compile(r"[0-9a-f]{32}")
_MAX_RECORD_BYTES = 512 * 1024
_MAX_RECORDS = 256
_DEFAULT_RETENTION = 24 * 60 * 60
_TYPES = {"hover_scan", "inspect_item", "inspect_many"}
_PRIVATE = re.compile(
    r"[@\\/\x00-\x1f\x7f-\x9f]|\b(?:account|password|e-?mail|whisper|chat|login|passcode|token|"
    r"пароль|аккаунт|почта|логин|чат)\b", re.IGNORECASE
)
# OCR can read a chat overlay or a login prompt inside an approved rectangle.
# Only known stat labels and typed quantities cross the persistence boundary.
_STATS = (
    ("Critical Damage", "Critical Strike Damage", "Критический урон", "Урон критического удара"),
    ("Critical Hit Chance", "Critical Strike Chance", "Шанс критического удара"),
    ("Mana Regeneration", "Mana Regeneration Rate", "Регенерация маны", "Скорость регенерации маны"),
    ("Life Regeneration", "Life Regeneration Rate", "Регенерация здоровья", "Скорость регенерации здоровья"),
    ("Life", "Жизнь", "Здоровье"),
    ("Mana", "Мана"),
    ("Energy Shield", "Энергетический щит"),
    ("Armour", "Armor", "Броня"),
    ("Evasion", "Уклонение"),
    ("Fire Resistance", "Сопротивление огню"),
    ("Cold Resistance", "Сопротивление холоду"),
    ("Lightning Resistance", "Сопротивление молнии"),
    ("Chaos Resistance", "Сопротивление хаосу"),
    ("Attack Speed", "Скорость атаки"),
    ("Cast Speed", "Скорость сотворения чар"),
    ("Movement Speed", "Скорость передвижения"),
)
_LABELS = {name.casefold(): name for names in _STATS for name in names}
_NUMBER = r"[+−-]?[0-9]{1,6}(?:[.,][0-9]{1,3})?"
_QUANTITY = re.compile(rf"(?P<number>{_NUMBER})\s*(?P<unit>%)?")
_LABELED = re.compile(rf"(?P<label>[^:\d]+?):?\s+(?P<quantity>{_NUMBER}\s*%?)")
_ITEM_LABEL = re.compile(r"[\w '’–-]{1,128}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _canonical(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _contains(outer: Rectangle, inner: Rectangle) -> bool:
    return (outer.left <= inner.left and outer.top <= inner.top
            and inner.left + inner.width <= outer.left + outer.width
            and inner.top + inner.height <= outer.top + outer.height)


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _private_permissions(path: Path, info: os.stat_result) -> bool:
    if os.name != "nt":
        return info.st_uid == os.getuid() and not info.st_mode & 0o077
    try:
        api = import_module("win32api")
        con = import_module("win32con")
        security = import_module("win32security")
        token = security.OpenProcessToken(api.GetCurrentProcess(), con.TOKEN_QUERY)
        try:
            user = security.GetTokenInformation(token, security.TokenUser)[0]
        finally:
            token.Close()
        sid = security.ConvertSidToStringSid
        trusted = {sid(user), "S-1-5-18", "S-1-5-32-544"}  # Current account, SYSTEM, Administrators.
        descriptor = security.GetNamedSecurityInfo(
            str(path), security.SE_FILE_OBJECT,
            security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION,
        )
        if sid(descriptor.GetSecurityDescriptorOwner()) not in trusted:
            return False
        acl = descriptor.GetSecurityDescriptorDacl()
        if acl is None:
            return False
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            ace_type, flags = ace[0]
            if ace_type == security.ACCESS_DENIED_ACE_TYPE:
                continue
            if ace_type != security.ACCESS_ALLOWED_ACE_TYPE:
                return False
            principal = sid(ace[2])
            if principal not in trusted and not (principal == "S-1-3-0" and flags & security.INHERIT_ONLY_ACE):
                return False  # Inherit-only CREATOR OWNER becomes the file owner's SID.
        return True
    except Exception as exc:
        # Persist nothing if ACLs cannot be read or the Windows dependency is missing.
        raise OSError("archive_permissions_unavailable") from exc


def _typed_tooltip(row: dict[str, Any]) -> dict[str, Any] | None:
    lines = [row["name"], *row.get("properties", ())]
    if any(not isinstance(line, str) or _PRIVATE.search(line) for line in lines):
        return None
    title = _LABELS.get(lines[0].strip().casefold())
    stats: list[dict[str, Any]] = []
    for line in lines:
        expression = line.strip()
        label = title
        if match := _LABELED.fullmatch(expression):
            expression = match["quantity"]
            label = _LABELS.get(match["label"].strip().casefold())
        number = _QUANTITY.fullmatch(expression)
        if label is None or number is None:
            continue
        # Do not preserve long bare digit sequences from a nearby overlay.
        value = float(number["number"].replace("−", "-").replace(",", "."))
        stats.append({"name": label, "value": int(value) if value.is_integer() else value,
                      "unit": "percent" if number["unit"] else "number"})
    if not stats:
        return None
    result: dict[str, Any] = {"name": title or stats[0]["name"], "stats": stats}
    if len(stats) == 1:
        result["value"] = stats[0]["value"]
    confidence = row.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) and 0 <= confidence <= 1:
        result["confidence"] = confidence
    return result


def _typed_item(row: dict[str, Any]) -> dict[str, Any] | None:
    item = row["item"]
    digest = row["fingerprint"]
    labels = {field: item[field] for field in ("name", "base_type", "item_class", "rarity")}
    if any(value is not None and (not isinstance(value, str) or not _ITEM_LABEL.fullmatch(value)
                                  or _PRIVATE.search(value)) for value in labels.values()):
        return None
    if not _DIGEST.fullmatch(digest):
        return None
    # Item copies are parsed by the game-specific parser, but miscellaneous
    # property strings can still contain unrelated text. Do not persist them.
    return {"name": labels["name"], "base_type": labels["base_type"], "rarity": labels["rarity"],
            "item_level": item["item_level"], "requirements": item["requirements"], "fingerprint": digest}


class ScanArchive:
    """No pixels, raw clipboard, input authorization, process IDs, or window titles."""

    def __init__(self, config: dict[str, Any], clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.root: Path | None = None
        self.regions: dict[str, tuple[Rectangle, ...]] = {}
        retention = config.get("scan_results_retention_seconds", _DEFAULT_RETENTION)
        self.retention = retention if type(retention) is int and 1 <= retention <= 30 * _DEFAULT_RETENTION else 0
        root = config.get("scan_results_dir")
        raw = config.get("scan_results_regions")
        if self.retention and isinstance(root, str) and isinstance(raw, dict) and raw:
            path = Path(os.path.expandvars(root))
            if path.is_absolute() and ".." not in path.parts and path.parent != path:
                try:
                    self.regions = {self._process(name): tuple(Rectangle.model_validate(rect) for rect in regions)
                                    for name, regions in raw.items() if isinstance(name, str) and isinstance(regions, list)}
                    self.root = path if any(self.regions.values()) else None
                except ValidationError:
                    pass  # Invalid scope disables persistence, never widens it.

    @staticmethod
    def _process(name: str) -> str:
        return PureWindowsPath(name).name.casefold()

    def _directory(self) -> Path | None:
        root = self.root
        if root is None:
            return None
        profile = None
        if os.name == "nt":
            # The interactive account's private profile supplies ACL inheritance.
            local = os.environ.get("LOCALAPPDATA")
            profile = Path(local) if local else None
            if profile not in root.parents:
                raise OSError("archive_outside_user_profile")
        for parent in reversed(root.parents):
            info = parent.lstat()
            if _linked(info) or not stat.S_ISDIR(info.st_mode):
                raise OSError("unsafe_archive_directory")
            if profile is None:
                if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                    raise OSError("unsafe_archive_directory")
            elif profile in parent.parents and not _private_permissions(parent, info):
                raise OSError("unsafe_archive_directory")
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode) or not _private_permissions(root, info):
            raise OSError("unsafe_archive_directory")
        return root

    def _purge(self, root: Path, now: float) -> None:
        live = []
        for path in root.iterdir():
            if path.suffix != ".json" or not _KEY.fullmatch(path.stem):
                continue
            info = path.lstat()
            if _linked(info) or not stat.S_ISREG(info.st_mode):
                continue
            if now - info.st_mtime >= self.retention:
                path.unlink(missing_ok=True)
            else:
                live.append((info.st_mtime, path))
        for _, path in sorted(live)[:-_MAX_RECORDS]:
            path.unlink(missing_ok=True)

    def _relative(self, frame: Frame, region: Rectangle) -> Rectangle:
        return Rectangle(left=frame.region.left - frame.window.bounds.left + region.left,
                         top=frame.region.top - frame.window.bounds.top + region.top,
                         width=region.width, height=region.height)

    def save(self, scan: Scan, frame: Frame, *, error: str | None = None) -> str:
        if self.root is None or scan.tool not in _TYPES:
            return "disabled"
        process = self._process(frame.window.process)
        permitted = self.regions.get(process, ())
        results: list[dict[str, Any]] = []
        refs: list[tuple[int, str]] = []
        try:
            for index, row in enumerate(scan.rows):
                if not row.get("usable") or not permitted:
                    continue
                zones = [self._relative(frame, frame.patch(row["x"], row["y"]))]
                if scan.tool == "hover_scan":
                    zones.append(self._relative(frame, Rectangle.model_validate(row["bounds"])))
                    item = _typed_tooltip(row)
                else:
                    if row.get("confirmation") not in {"pid_matched", "tooltip_confirmed", "repeat_copy_confirmed"}:
                        continue
                    item = _typed_item(row)
                if item is not None and all(any(_contains(region, zone) for region in permitted) for zone in zones):
                    ref = f"item:{index}"
                    results.append({"ref": ref, "scopes": [zone.model_dump() for zone in zones], "item": item})
                    refs.append((index, ref))
            if not results:
                return "no_approved_results"
            root = self._directory()
            assert root is not None
            now = self.clock()
            complete = error is None and (scan.checkpoint is None or scan.checkpoint.next_index >= scan.total)
            record = {"version": 1, "operation_id": scan.operation_id, "tool": scan.tool, "captured_at": now,
                      "process": process, "results": results, "complete": complete}
            envelope = {"record": record, "checksum_sha256": sha256(_canonical(record)).hexdigest()}
            raw = _canonical(envelope)
            if len(raw) > _MAX_RECORD_BYTES:
                return "record_too_large"
            with tempfile.NamedTemporaryFile(dir=root, prefix=".scan-", delete=False) as handle:
                temporary = Path(handle.name)
                try:
                    if not _private_permissions(temporary, os.fstat(handle.fileno())):
                        raise OSError("unsafe_archive_permissions")
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                except BaseException:
                    handle.close()
                    temporary.unlink(missing_ok=True)
                    raise
            try:
                os.replace(temporary, root / f"{scan.operation_id}.json")
            finally:
                temporary.unlink(missing_ok=True)
            self._purge(root, now)
            for index, ref in refs:
                scan.rows[index]["history_ref"] = ref
            return "stored"
        except (KeyError, TypeError, ValueError, OSError, FrameRefusal):
            return "archive_unavailable"

    def get(self, operation_id: str, allowed: Callable[[str], bool]) -> dict[str, Any]:
        if not _KEY.fullmatch(operation_id):
            raise FrameRefusal("scan_not_available")
        try:
            root = self._directory()
            if root is None:
                raise FrameRefusal("scan_not_available")
            now = self.clock()
            self._purge(root, now)
            path = root / f"{operation_id}.json"
            info = path.lstat()
            if (_linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not _private_permissions(path, info)):
                raise FrameRefusal("scan_not_available")
            with path.open("rb") as handle:
                raw = handle.read(_MAX_RECORD_BYTES + 1)
            if len(raw) > _MAX_RECORD_BYTES:
                raise FrameRefusal("archive_integrity_failed")
            envelope = json.loads(raw)
            record = envelope["record"]
            digest = sha256(_canonical(record)).hexdigest()
            if (digest != envelope["checksum_sha256"] or record["version"] != 1
                    or record["operation_id"] != operation_id or record["tool"] not in _TYPES):
                raise FrameRefusal("archive_integrity_failed")
            age = now - record["captured_at"]
            if age < 0 or age >= self.retention:
                raise FrameRefusal("scan_not_available")
            if not allowed(record["tool"]):
                raise FrameRefusal("policy_denied")
            regions = self.regions.get(record["process"], ())
            if not all(any(_contains(region, Rectangle.model_validate(zone)) for region in regions)
                       for result in record["results"] for zone in result["scopes"]):
                raise FrameRefusal("policy_denied")
            return {"operation_id": operation_id, "tool": record["tool"], "captured_at": record["captured_at"],
                    "complete": record["complete"], "historical": True, "fresh": False,
                    "checksum_sha256": digest, "results": [{"ref": row["ref"], **row["item"]} for row in record["results"]]}
        except FileNotFoundError as exc:
            raise FrameRefusal("scan_not_available") from exc
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
            raise FrameRefusal("archive_integrity_failed") from exc
