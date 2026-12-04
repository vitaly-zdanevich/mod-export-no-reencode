"""Pure-Python parser for Audacity .aup3/.aup4, legacy .aup, and exported label .txt files."""

from __future__ import annotations

import sqlite3
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

# FieldTypes from Audacity's au3-project-file-io/ProjectSerializer.cpp
FT_CHAR_SIZE = 0
FT_START_TAG = 1
FT_END_TAG = 2
FT_STRING = 3
FT_INT = 4
FT_BOOL = 5
FT_LONG = 6
FT_LONG_LONG = 7
FT_SIZE_T = 8
FT_FLOAT = 9
FT_DOUBLE = 10
FT_DATA = 11
FT_RAW = 12
FT_PUSH = 13
FT_POP = 14
FT_NAME = 15
FT_BLOB = 16

SQLITE_MAGIC = b"SQLite format 3\x00"


class ProjectParseError(ValueError):
    """Raised when an Audacity project or label file cannot be parsed."""


@dataclass
class BinXmlNode:
    tag: str
    attrs: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    children: list[BinXmlNode] = field(default_factory=list)
    blobs: dict[str, bytes] = field(default_factory=dict)

    def find_all(self, tag: str) -> list[BinXmlNode]:
        return [child for child in self.children if child.tag == tag]

    def find_first(self, tag: str) -> BinXmlNode | None:
        for child in self.children:
            if child.tag == tag:
                return child
        return None


@dataclass
class WaveClipInfo:
    name: str
    offset: float
    trim_left: float
    trim_right: float
    num_samples: int
    sample_rate: float
    cent_shift: int = 0
    stretch_ratio: float = 1.0
    envelope_points: list[tuple[float, float]] = field(default_factory=list)
    has_sequence_info: bool = True

    @property
    def sequence_duration(self) -> float:
        if self.sample_rate <= 0:
            return 0.0
        return self.num_samples / self.sample_rate

    @property
    def source_start(self) -> float:
        return max(0.0, self.trim_left)

    @property
    def source_end(self) -> float:
        return max(self.source_start, self.sequence_duration - self.trim_right)

    @property
    def play_start(self) -> float:
        return self.offset + self.trim_left

    @property
    def play_end(self) -> float:
        return self.offset + self.sequence_duration * self.stretch_ratio - self.trim_right

    @property
    def has_non_unity_envelope(self) -> bool:
        return any(abs(val - 1.0) > 1e-6 for _, val in self.envelope_points)


@dataclass
class WaveTrackInfo:
    index: int
    name: str
    rate: float
    channels: int
    mute: bool
    solo: bool
    gain: float
    pan: float
    active_effects: list[str] = field(default_factory=list)
    clips: list[WaveClipInfo] = field(default_factory=list)


@dataclass
class LabelInfo:
    start: float
    end: float
    title: str = ""

    @property
    def is_point(self) -> bool:
        return abs(self.end - self.start) < 1e-9


@dataclass
class LabelTrackInfo:
    index: int
    name: str
    labels: list[LabelInfo] = field(default_factory=list)


@dataclass
class AudacityProjectInfo:
    path: Path
    source_kind: str  # "aup3", "aup", "labels_txt"
    audacity_version: str = ""
    project_rate: float = 0.0
    used_autosave: bool = False
    has_autosave: bool = False
    master_active_effects: list[str] = field(default_factory=list)
    wave_tracks: list[WaveTrackInfo] = field(default_factory=list)
    label_tracks: list[LabelTrackInfo] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)


def _decode_string(raw: bytes, char_size: int) -> str:
    if char_size == 1:
        return raw.decode("utf-8", errors="replace")
    if char_size == 2:
        return raw.decode("utf-16-le", errors="replace")
    if char_size == 4:
        return raw.decode("utf-32-le", errors="replace")
    raise ProjectParseError(f"Unsupported binary XML character size: {char_size}")


def _encode_string(text: str, char_size: int) -> bytes:
    if char_size == 1:
        return text.encode("utf-8")
    if char_size == 2:
        return text.encode("utf-16-le")
    if char_size == 4:
        return text.encode("utf-32-le")
    raise ValueError(f"Unsupported binary XML character size: {char_size}")


def decode_binary_xml(data: bytes) -> list[BinXmlNode]:
    """Decode Audacity's binary XML stream (dict + doc blobs concatenated)."""
    pos = 0
    total = len(data)
    char_size = 1
    ids: dict[int, str] = {}
    id_stack: list[dict[int, str]] = []
    node_stack: list[BinXmlNode] = []
    roots: list[BinXmlNode] = []

    def require(count: int) -> None:
        if count < 0 or pos + count > total:
            raise ProjectParseError(
                f"Unexpected end of binary XML at offset {pos} (need {count} bytes, have {total - pos})"
            )

    def lookup(name_id: int) -> str:
        try:
            return ids[name_id]
        except KeyError as exc:
            raise ProjectParseError(
                f"Unknown binary XML dictionary ID {name_id} at offset {pos}"
            ) from exc

    def current_node() -> BinXmlNode:
        if not node_stack:
            raise ProjectParseError(
                f"Attribute/data encountered outside of any XML tag at offset {pos}"
            )
        return node_stack[-1]

    while pos < total:
        ft = data[pos]
        pos += 1

        if ft == FT_CHAR_SIZE:
            require(1)
            char_size = data[pos]
            pos += 1
            if char_size not in (1, 2, 4):
                raise ProjectParseError(f"Invalid FT_CharSize value: {char_size}")

        elif ft == FT_PUSH:
            id_stack.append(ids)
            ids = {}

        elif ft == FT_POP:
            if not id_stack:
                raise ProjectParseError(f"FT_Pop with empty dictionary stack at offset {pos}")
            ids = id_stack.pop()

        elif ft == FT_NAME:
            require(4)
            name_id, byte_len = struct.unpack_from("<HH", data, pos)
            pos += 4
            require(byte_len)
            ids[name_id] = _decode_string(data[pos : pos + byte_len], char_size)
            pos += byte_len

        elif ft == FT_START_TAG:
            require(2)
            (name_id,) = struct.unpack_from("<H", data, pos)
            pos += 2
            node = BinXmlNode(tag=lookup(name_id))
            if node_stack:
                node_stack[-1].children.append(node)
            else:
                roots.append(node)
            node_stack.append(node)

        elif ft == FT_END_TAG:
            require(2)
            (name_id,) = struct.unpack_from("<H", data, pos)
            pos += 2
            tag_name = lookup(name_id)
            if not node_stack:
                raise ProjectParseError(f"Unexpected closing tag </{tag_name}> at offset {pos}")
            closed = node_stack.pop()
            if closed.tag != tag_name:
                raise ProjectParseError(
                    f"Mismatched closing tag </{tag_name}> for <{closed.tag}> at offset {pos}"
                )

        elif ft == FT_STRING:
            require(6)
            name_id, byte_len = struct.unpack_from("<Hi", data, pos)
            pos += 6
            require(byte_len)
            value = _decode_string(data[pos : pos + byte_len], char_size)
            pos += byte_len
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_INT:
            require(6)
            name_id, value = struct.unpack_from("<Hi", data, pos)
            pos += 6
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_BOOL:
            require(3)
            name_id, value = struct.unpack_from("<HB", data, pos)
            pos += 3
            current_node().attrs[lookup(name_id)] = bool(value)

        elif ft == FT_LONG:
            require(6)
            name_id, value = struct.unpack_from("<Hi", data, pos)
            pos += 6
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_LONG_LONG:
            require(10)
            name_id, value = struct.unpack_from("<Hq", data, pos)
            pos += 10
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_SIZE_T:
            require(6)
            name_id, value = struct.unpack_from("<HI", data, pos)
            pos += 6
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_FLOAT:
            require(10)
            name_id, value, _digits = struct.unpack_from("<Hfi", data, pos)
            pos += 10
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_DOUBLE:
            require(14)
            name_id, value, _digits = struct.unpack_from("<Hdi", data, pos)
            pos += 14
            current_node().attrs[lookup(name_id)] = value

        elif ft == FT_DATA:
            require(4)
            (byte_len,) = struct.unpack_from("<i", data, pos)
            pos += 4
            require(byte_len)
            text = _decode_string(data[pos : pos + byte_len], char_size)
            pos += byte_len
            current_node().text += text

        elif ft == FT_RAW:
            require(4)
            (byte_len,) = struct.unpack_from("<i", data, pos)
            pos += 4
            require(byte_len)
            pos += byte_len

        elif ft == FT_BLOB:
            require(6)
            name_id, byte_len = struct.unpack_from("<Hi", data, pos)
            pos += 6
            require(byte_len)
            blob = data[pos : pos + byte_len]
            pos += byte_len
            current_node().blobs[lookup(name_id)] = blob

        else:
            raise ProjectParseError(f"Unknown binary XML field type {ft} at offset {pos - 1}")

    return roots


def encode_binary_xml(root: BinXmlNode, char_size: int = 1) -> tuple[bytes, bytes]:
    """Encode a BinXmlNode tree into Audacity's (dict_blob, doc_blob) pair."""
    if char_size not in (1, 2, 4):
        raise ValueError(f"Unsupported char_size: {char_size}")

    dict_buf = bytearray([FT_CHAR_SIZE, char_size])
    doc_buf = bytearray()
    name_to_id: dict[str, int] = {}

    def intern(name: str) -> int:
        existing = name_to_id.get(name)
        if existing is not None:
            return existing
        name_id = len(name_to_id)
        name_to_id[name] = name_id
        encoded = _encode_string(name, char_size)
        dict_buf.append(FT_NAME)
        dict_buf.extend(struct.pack("<HH", name_id, len(encoded)))
        dict_buf.extend(encoded)
        return name_id

    def write_node(node: BinXmlNode) -> None:
        tag_id = intern(node.tag)
        doc_buf.append(FT_START_TAG)
        doc_buf.extend(struct.pack("<H", tag_id))

        for key, value in node.attrs.items():
            attr_id = intern(key)
            if isinstance(value, bool):
                doc_buf.append(FT_BOOL)
                doc_buf.extend(struct.pack("<HB", attr_id, int(value)))
            elif isinstance(value, int):
                if -(2**31) <= value < 2**31:
                    doc_buf.append(FT_INT)
                    doc_buf.extend(struct.pack("<Hi", attr_id, value))
                else:
                    doc_buf.append(FT_LONG_LONG)
                    doc_buf.extend(struct.pack("<Hq", attr_id, value))
            elif isinstance(value, float):
                doc_buf.append(FT_DOUBLE)
                doc_buf.extend(struct.pack("<Hdi", attr_id, value, 8))
            elif isinstance(value, str):
                encoded = _encode_string(value, char_size)
                doc_buf.append(FT_STRING)
                doc_buf.extend(struct.pack("<Hi", attr_id, len(encoded)))
                doc_buf.extend(encoded)
            else:
                raise TypeError(f"Unsupported attribute value type for {key!r}: {type(value)}")

        for blob_key, blob_val in node.blobs.items():
            blob_id = intern(blob_key)
            doc_buf.append(FT_BLOB)
            doc_buf.extend(struct.pack("<Hi", blob_id, len(blob_val)))
            doc_buf.extend(blob_val)

        if node.text:
            encoded_text = _encode_string(node.text, char_size)
            doc_buf.append(FT_DATA)
            doc_buf.extend(struct.pack("<i", len(encoded_text)))
            doc_buf.extend(encoded_text)

        for child in node.children:
            write_node(child)

        doc_buf.append(FT_END_TAG)
        doc_buf.extend(struct.pack("<H", tag_id))

    write_node(root)
    return bytes(dict_buf), bytes(doc_buf)


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes"):
            return True
        if lowered in ("0", "false", "no", ""):
            return False
    return default


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _extract_active_effects(parent: BinXmlNode) -> list[str]:
    active: list[str] = []
    for effects_node in parent.find_all("effects"):
        if not _as_bool(effects_node.attrs.get("active"), True):
            continue
        for effect_node in effects_node.find_all("effect"):
            if _as_bool(effect_node.attrs.get("active"), True):
                eff_id = _as_str(effect_node.attrs.get("id"), "unknown-effect")
                active.append(eff_id)
    return active


def _extract_project_tree(
    project_node: BinXmlNode,
    path: Path,
    source_kind: str,
    *,
    used_autosave: bool = False,
    has_autosave: bool = False,
) -> AudacityProjectInfo:
    if project_node.tag != "project":
        raise ProjectParseError(f"Expected root <project> tag, got <{project_node.tag}>")

    project_rate = _as_float(project_node.attrs.get("rate"), 0.0)
    info = AudacityProjectInfo(
        path=path,
        source_kind=source_kind,
        audacity_version=_as_str(project_node.attrs.get("audacityversion"), ""),
        project_rate=project_rate,
        used_autosave=used_autosave,
        has_autosave=has_autosave,
        master_active_effects=_extract_active_effects(project_node),
    )

    # Parse <tags><tag name="..." value="..."/></tags>
    for tags_node in project_node.find_all("tags"):
        for tag_node in tags_node.find_all("tag"):
            name = _as_str(tag_node.attrs.get("name"))
            value = _as_str(tag_node.attrs.get("value"))
            if name:
                info.tags[name] = value

    # Parse tracks, merging stereo linked pairs (first <wavetrack linked="1"> + next <wavetrack>)
    skip_next_wavetrack = False
    wave_idx = 0
    label_idx = 0

    for child in project_node.children:
        if child.tag == "wavetrack":
            if skip_next_wavetrack:
                skip_next_wavetrack = False
                continue

            linked = _as_int(child.attrs.get("linked"), 0)
            channels = 2 if linked != 0 else 1
            if linked != 0:
                skip_next_wavetrack = True

            track_rate = _as_float(child.attrs.get("rate"), project_rate)
            clips: list[WaveClipInfo] = []

            for clip_node in child.find_all("waveclip"):
                seq_node = clip_node.find_first("sequence")
                num_samples = _as_int(seq_node.attrs.get("numsamples"), 0) if seq_node else 0

                env_points: list[tuple[float, float]] = []
                env_node = clip_node.find_first("envelope")
                if env_node is not None:
                    for pt in env_node.find_all("controlpoint"):
                        env_points.append(
                            (
                                _as_float(pt.attrs.get("t"), 0.0),
                                _as_float(pt.attrs.get("val"), 1.0),
                            )
                        )
                    env_points.sort(key=lambda item: item[0])

                clips.append(
                    WaveClipInfo(
                        name=_as_str(clip_node.attrs.get("name"), ""),
                        offset=_as_float(clip_node.attrs.get("offset"), 0.0),
                        trim_left=_as_float(clip_node.attrs.get("trimLeft"), 0.0),
                        trim_right=_as_float(clip_node.attrs.get("trimRight"), 0.0),
                        num_samples=num_samples,
                        sample_rate=track_rate,
                        cent_shift=_as_int(clip_node.attrs.get("centShift"), 0),
                        stretch_ratio=_as_float(clip_node.attrs.get("clipStretchRatio"), 1.0),
                        envelope_points=env_points,
                    )
                )

            # Fallback for very old .aup files where <sequence> lived directly inside <wavetrack>
            if not clips:
                seq_node = child.find_first("sequence")
                if seq_node is not None:
                    clips.append(
                        WaveClipInfo(
                            name=_as_str(child.attrs.get("name"), ""),
                            offset=_as_float(child.attrs.get("offset"), 0.0),
                            trim_left=0.0,
                            trim_right=0.0,
                            num_samples=_as_int(seq_node.attrs.get("numsamples"), 0),
                            sample_rate=track_rate,
                        )
                    )

            info.wave_tracks.append(
                WaveTrackInfo(
                    index=wave_idx,
                    name=_as_str(child.attrs.get("name"), f"Track {wave_idx + 1}"),
                    rate=track_rate,
                    channels=channels,
                    mute=_as_bool(child.attrs.get("mute"), False),
                    solo=_as_bool(child.attrs.get("solo"), False),
                    gain=_as_float(child.attrs.get("gain"), 1.0),
                    pan=_as_float(child.attrs.get("pan"), 0.0),
                    active_effects=_extract_active_effects(child),
                    clips=clips,
                )
            )
            wave_idx += 1

        elif child.tag == "labeltrack":
            skip_next_wavetrack = False
            labels: list[LabelInfo] = []
            for lbl in child.find_all("label"):
                t0 = _as_float(lbl.attrs.get("t"), 0.0)
                t1 = _as_float(lbl.attrs.get("t1"), t0)
                if t1 < t0:
                    t0, t1 = t1, t0
                labels.append(
                    LabelInfo(
                        start=t0,
                        end=t1,
                        title=_as_str(lbl.attrs.get("title"), ""),
                    )
                )
            info.label_tracks.append(
                LabelTrackInfo(
                    index=label_idx,
                    name=_as_str(child.attrs.get("name"), f"Label Track {label_idx + 1}"),
                    labels=labels,
                )
            )
            label_idx += 1
        else:
            skip_next_wavetrack = False

    return info


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    resolved = path.resolve()
    encoded = quote(str(resolved), safe="/:")
    has_wal = Path(f"{resolved}-wal").exists()
    if not has_wal:
        return sqlite3.connect(f"file:{encoded}?mode=ro&immutable=1", uri=True)
    try:
        return sqlite3.connect(f"file:{encoded}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        return sqlite3.connect(f"file:{encoded}?mode=ro&immutable=1", uri=True)


def parse_aup3(path: Path, *, use_autosave: bool = False) -> AudacityProjectInfo:
    """Parse an Audacity 3/4 SQLite project file (.aup3 / .aup4)."""
    con = _open_sqlite_readonly(path)
    try:
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "project" not in tables and "autosave" not in tables:
            raise ProjectParseError(
                f"{path} is a SQLite database but has no Audacity project/autosave table"
            )

        def fetch_blob(table: str) -> tuple[bytes, bytes] | None:
            if table not in tables:
                return None
            row = con.execute(f"SELECT dict, doc FROM {table} WHERE id = 1").fetchone()
            if row is None:
                row = con.execute(f"SELECT dict, doc FROM {table} LIMIT 1").fetchone()
            if row is None or not row[0] or not row[1]:
                return None
            return bytes(row[0]), bytes(row[1])

        autosave_row = fetch_blob("autosave")
        project_row = fetch_blob("project")
        has_autosave = autosave_row is not None

        if use_autosave:
            if autosave_row is None:
                raise ProjectParseError(f"No autosave document found in {path}")
            dict_blob, doc_blob = autosave_row
            used_autosave = True
        elif project_row is not None:
            dict_blob, doc_blob = project_row
            used_autosave = False
        elif autosave_row is not None:
            dict_blob, doc_blob = autosave_row
            used_autosave = True
        else:
            raise ProjectParseError(f"No saved or autosaved project document found in {path}")
    finally:
        con.close()

    roots = decode_binary_xml(dict_blob + doc_blob)
    project_node = next((node for node in roots if node.tag == "project"), None)
    if project_node is None:
        raise ProjectParseError(f"No <project> element found in {path}")

    return _extract_project_tree(
        project_node,
        path=path,
        source_kind="aup3",
        used_autosave=used_autosave,
        has_autosave=has_autosave,
    )


def _et_to_binxml(elem: ET.Element) -> BinXmlNode:
    tag = elem.tag.split("}", 1)[-1]
    return BinXmlNode(
        tag=tag,
        attrs=dict(elem.attrib),
        text=elem.text or "",
        children=[_et_to_binxml(child) for child in elem],
    )


def parse_aup_xml(path: Path) -> AudacityProjectInfo:
    """Parse a legacy Audacity 2.x XML project file (.aup)."""
    try:
        tree = ET.parse(path)
    except ET.ParseError as exc:
        raise ProjectParseError(f"Failed to parse XML project {path}: {exc}") from exc
    root = _et_to_binxml(tree.getroot())
    return _extract_project_tree(root, path=path, source_kind="aup")


def parse_labels_txt(path: Path) -> AudacityProjectInfo:
    """Parse an Audacity exported label text file (tab-separated start, end, [title])."""
    labels: list[LabelInfo] = []
    with path.open("r", encoding="utf-8-sig") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            # Audacity writes optional spectral-selection continuation lines starting with '\'
            if line.startswith("\\"):
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                parts = line.split()
            if len(parts) < 2:
                raise ProjectParseError(
                    f"{path}:{line_no}: expected at least 2 columns (start, end)"
                )
            try:
                t0 = float(parts[0].replace(",", "."))
                t1 = float(parts[1].replace(",", "."))
            except ValueError as exc:
                raise ProjectParseError(f"{path}:{line_no}: invalid timestamp in {line!r}") from exc
            if t1 < t0:
                t0, t1 = t1, t0
            title = parts[2].strip() if len(parts) >= 3 else ""
            labels.append(LabelInfo(start=t0, end=t1, title=title))

    return AudacityProjectInfo(
        path=path,
        source_kind="labels_txt",
        label_tracks=[LabelTrackInfo(index=0, name=path.stem, labels=labels)],
    )


def _is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def load_project(path: Path, *, use_autosave: bool = False) -> AudacityProjectInfo:
    """Load an Audacity .aup3/.aup4 project, legacy .aup XML, or exported labels .txt."""
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")

    suffix = path.suffix.lower()
    if suffix in (".aup3", ".aup4") or _is_sqlite_file(path):
        return parse_aup3(path, use_autosave=use_autosave)
    if suffix == ".aup":
        return parse_aup_xml(path)
    if suffix in (".txt", ".tsv", ".labels"):
        return parse_labels_txt(path)

    # Fallback: sniff XML vs labels text
    head = path.read_bytes()[:256].lstrip()
    if head.startswith(b"<"):
        return parse_aup_xml(path)
    return parse_labels_txt(path)
