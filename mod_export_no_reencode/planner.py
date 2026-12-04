"""Convert parsed Audacity project tracks/clips or labels into stream-copy cut segments."""

from __future__ import annotations

from dataclasses import dataclass, field

from .aup import AudacityProjectInfo, LabelTrackInfo, WaveTrackInfo
from .bitstream import Chapter, linear_gain_to_db

MIN_SEGMENT_SEC = 1e-3
GAP_THRESHOLD_SEC = 0.02
DURATION_MISMATCH_TOLERANCE_SEC = 0.25


class PlanningError(ValueError):
    """Raised when a stream-copy export plan cannot be constructed."""


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    label: str = ""
    timeline_start: float | None = None
    is_silence: bool = False
    envelope_points: tuple[tuple[float, float], ...] = ()
    envelope_default: float = 1.0
    envelope_origin: float = 0.0

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class ExportPlan:
    mode: str  # "clips" or "labels"
    segments: list[Segment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_description: str = ""
    has_destructive_edit_warning: bool = False
    collapsed_gaps: bool = False
    track_gain: float = 1.0
    has_envelope_gain: bool = False
    chapters: list[Chapter] = field(default_factory=list)

    @property
    def total_duration(self) -> float:
        return sum(seg.duration for seg in self.segments)


def _audible_wave_tracks(project: AudacityProjectInfo) -> list[WaveTrackInfo]:
    if not project.wave_tracks:
        return []
    any_solo = any(track.solo for track in project.wave_tracks)
    return [track for track in project.wave_tracks if (track.solo if any_solo else not track.mute)]


def _select_wave_track(
    project: AudacityProjectInfo,
    selector: str | None,
    warnings: list[str],
) -> WaveTrackInfo:
    if not project.wave_tracks:
        raise PlanningError("Project contains no wave tracks.")

    if selector is not None:
        if selector.isdigit():
            idx = int(selector)
            if 0 <= idx < len(project.wave_tracks):
                return project.wave_tracks[idx]
            raise PlanningError(
                f"Wave track index {idx} out of range (0..{len(project.wave_tracks) - 1})."
            )
        lowered = selector.lower()
        for track in project.wave_tracks:
            if track.name.lower() == lowered:
                return track
        available = ", ".join(f"{t.index}:{t.name!r}" for t in project.wave_tracks)
        raise PlanningError(f"Wave track {selector!r} not found. Available: {available}")

    audible = [t for t in _audible_wave_tracks(project) if t.clips]
    if not audible:
        raise PlanningError("No audible wave tracks with clips found in project.")
    if len(audible) > 1:
        names = ", ".join(f"{t.index}:{t.name!r}" for t in audible)
        warnings.append(
            f"Multiple audible wave tracks found ({names}); FFmpeg stream copy cannot mix tracks. "
            f"Using track {audible[0].index} ({audible[0].name!r}). Pass --track to choose another."
        )
    return audible[0]


def _select_label_track(
    project: AudacityProjectInfo,
    selector: str | None,
    warnings: list[str],
) -> LabelTrackInfo:
    if not project.label_tracks:
        raise PlanningError("Project contains no label tracks.")

    if selector is not None:
        if selector.isdigit():
            idx = int(selector)
            if 0 <= idx < len(project.label_tracks):
                return project.label_tracks[idx]
            raise PlanningError(
                f"Label track index {idx} out of range (0..{len(project.label_tracks) - 1})."
            )
        lowered = selector.lower()
        for track in project.label_tracks:
            if track.name.lower() == lowered:
                return track
        available = ", ".join(f"{t.index}:{t.name!r}" for t in project.label_tracks)
        raise PlanningError(f"Label track {selector!r} not found. Available: {available}")

    non_empty = [t for t in project.label_tracks if t.labels]
    if not non_empty:
        raise PlanningError("All label tracks are empty.")
    if len(non_empty) > 1:
        names = ", ".join(f"{t.index}:{t.name!r}" for t in non_empty)
        warnings.append(
            f"Multiple non-empty label tracks found ({names}); using label track "
            f"{non_empty[0].index} ({non_empty[0].name!r}). Pass --label-track to choose another."
        )
    return non_empty[0]


def _has_clip_edits(track: WaveTrackInfo) -> bool:
    if len(track.clips) != 1:
        return True
    clip = track.clips[0]
    return clip.trim_left > 1e-4 or clip.trim_right > 1e-4


def _invert_segments(segments: list[Segment], media_duration: float) -> list[Segment]:
    if media_duration <= 0:
        raise PlanningError("Cannot invert segments without a known positive media duration.")

    clamped: list[tuple[float, float]] = []
    for seg in segments:
        s = max(0.0, min(media_duration, seg.start))
        e = max(0.0, min(media_duration, seg.end))
        if e - s > MIN_SEGMENT_SEC:
            clamped.append((s, e))

    if not clamped:
        return [Segment(0.0, media_duration)]

    clamped.sort()
    merged: list[tuple[float, float]] = [clamped[0]]
    for s, e in clamped[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + MIN_SEGMENT_SEC:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))

    kept: list[Segment] = []
    cursor = 0.0
    for s, e in merged:
        if s - cursor > MIN_SEGMENT_SEC:
            kept.append(Segment(cursor, s))
        cursor = max(cursor, e)
    if media_duration - cursor > MIN_SEGMENT_SEC:
        kept.append(Segment(cursor, media_duration))

    return kept


def _plan_from_clips(
    project: AudacityProjectInfo,
    media_duration: float | None,
    track_selector: str | None,
    invert: bool,
    preserve_gaps: bool,
    warnings: list[str],
    codec: str | None = None,
    apply_gain: bool = True,
) -> ExportPlan:
    track = _select_wave_track(project, track_selector, warnings)
    if not track.clips:
        raise PlanningError(f"Selected wave track {track.name!r} has no clips.")

    codec_lower = (codec or "").lower()
    if project.master_active_effects:
        warnings.append(
            f"Master realtime effects are active ({', '.join(project.master_active_effects)}); "
            "they will be ignored during stream copy."
        )
    if track.active_effects:
        warnings.append(
            f"Track realtime effects are active ({', '.join(track.active_effects)}); "
            "they will be ignored during stream copy."
        )
    if abs(track.gain - 1.0) > 1e-4:
        gain_db = linear_gain_to_db(track.gain)
        if not apply_gain or not codec_lower:
            warnings.append(
                f"Track gain is {track.gain:.3f} ({gain_db:+.2f} dB, not 1.0); "
                "volume changes are ignored during stream copy."
            )
        elif codec_lower not in ("opus", "mp3"):
            warnings.append(
                f"Track gain ({gain_db:+.2f} dB) will be written as a REPLAYGAIN_TRACK_GAIN "
                "metadata tag (players without ReplayGain enabled, such as browsers, may ignore it)."
            )
    if abs(track.pan) > 1e-4:
        warnings.append(
            f"Track pan is {track.pan:.3f} (not 0.0); pan changes are ignored during stream copy."
        )

    sorted_clips = sorted(track.clips, key=lambda c: (c.play_start, c.play_end))
    segments: list[Segment] = []
    prev_play_end: float | None = None
    has_destructive_edit_warning = False
    collapsed_gaps = False
    has_envelope_gain = False

    for idx, clip in enumerate(sorted_clips):
        if clip.cent_shift != 0 or abs(clip.stretch_ratio - 1.0) > 1e-4:
            warnings.append(
                f"Clip {idx + 1} ({clip.name!r}) has pitch/speed changes "
                f"(centShift={clip.cent_shift}, stretch={clip.stretch_ratio:.4f}); "
                "these are ignored during stream copy."
            )
        if clip.has_non_unity_envelope:
            if apply_gain and codec_lower == "mp3" and not invert:
                has_envelope_gain = True
            else:
                warnings.append(
                    f"Clip {idx + 1} ({clip.name!r}) has envelope volume points; "
                    "envelopes are only applied losslessly for MP3 (1.5 dB steps) and are "
                    "ignored for other codecs."
                )

        if media_duration is not None and clip.has_sequence_info and clip.sequence_duration > 0:
            diff = abs(clip.sequence_duration - media_duration)
            if diff > DURATION_MISMATCH_TOLERANCE_SEC:
                has_destructive_edit_warning = True
                warnings.append(
                    f"Clip {idx + 1} ({clip.name!r}) underlying sequence duration "
                    f"({clip.sequence_duration:.3f}s) differs from input media duration "
                    f"({media_duration:.3f}s) by {diff:.3f}s. Ordinary destructive Delete/Cut "
                    "(Delete/Backspace/Ctrl+K) inside a clip erases source timestamp mapping, "
                    "so stream copy may export the wrong range (e.g. starting from 0:00). "
                    "Undo and use Edit > Remove Special > Delete and leave gap (Ctrl+Alt+K), "
                    "drag clip edges inward, or use Labels (Ctrl+B) with --mode labels."
                )

        start = clip.source_start
        end = clip.source_end
        if media_duration is not None:
            end = min(end, media_duration)
        if end - start > MIN_SEGMENT_SEC:
            if prev_play_end is not None:
                gap = clip.play_start - prev_play_end
                if gap > GAP_THRESHOLD_SEC and not invert:
                    if preserve_gaps:
                        segments.append(
                            Segment(
                                start=0.0,
                                end=gap,
                                label="silence",
                                timeline_start=prev_play_end,
                                is_silence=True,
                            )
                        )
                    else:
                        collapsed_gaps = True
                elif gap < -0.05:
                    warnings.append(
                        f"Clips {idx} and {idx + 1} overlap by {-gap:.3f}s on the timeline."
                    )
            env_pts = (
                tuple(clip.envelope_points) if (apply_gain and clip.has_non_unity_envelope) else ()
            )
            segments.append(
                Segment(
                    start=start,
                    end=end,
                    label=clip.name,
                    timeline_start=clip.play_start,
                    envelope_points=env_pts,
                    envelope_origin=start,
                )
            )
            prev_play_end = clip.play_end

    if invert:
        effective_duration = media_duration
        if effective_duration is None and sorted_clips:
            effective_duration = max(c.sequence_duration for c in sorted_clips)
        if effective_duration is None or effective_duration <= 0:
            raise PlanningError("Cannot invert clip segments without a known media duration.")
        segments = _invert_segments(segments, effective_duration)

    if not segments:
        raise PlanningError("Resulting export plan has no non-empty segments.")

    return ExportPlan(
        mode="clips",
        segments=segments,
        warnings=warnings,
        source_description=f"wave track {track.index} ({track.name!r}, {len(track.clips)} clip(s))",
        has_destructive_edit_warning=has_destructive_edit_warning,
        collapsed_gaps=collapsed_gaps,
        track_gain=track.gain if apply_gain else 1.0,
        has_envelope_gain=has_envelope_gain,
    )


def _plan_from_labels(
    project: AudacityProjectInfo,
    media_duration: float | None,
    label_track_selector: str | None,
    invert: bool,
    warnings: list[str],
) -> ExportPlan:
    label_track = _select_label_track(project, label_track_selector, warnings)
    labels = sorted(label_track.labels, key=lambda lbl: (lbl.start, lbl.end))
    if not labels:
        raise PlanningError(f"Label track {label_track.name!r} has no labels.")

    all_points = all(lbl.is_point for lbl in labels)
    segments: list[Segment] = []

    if all_points:
        if invert:
            raise PlanningError(
                "--invert requires region labels (start < end), not point labels (start == end)."
            )
        if media_duration is None or media_duration <= 0:
            raise PlanningError(
                "Point labels require a known media duration (provide an input media file)."
            )
        if labels[0].start > MIN_SEGMENT_SEC:
            segments.append(Segment(start=0.0, end=min(labels[0].start, media_duration), label=""))
        for idx, lbl in enumerate(labels):
            start = max(0.0, min(lbl.start, media_duration))
            next_start = labels[idx + 1].start if idx + 1 < len(labels) else media_duration
            end = max(start, min(next_start, media_duration))
            if end - start > MIN_SEGMENT_SEC:
                segments.append(Segment(start=start, end=end, label=lbl.title))
    else:
        for lbl in labels:
            if lbl.is_point:
                warnings.append(
                    f"Skipping point label {lbl.title!r} at {lbl.start:.3f}s in a region-label track."
                )
                continue
            start = max(0.0, lbl.start)
            end = lbl.end
            if media_duration is not None:
                if start >= media_duration:
                    warnings.append(
                        f"Skipping label {lbl.title!r} ({start:.3f}s..{end:.3f}s) past media end ({media_duration:.3f}s)."
                    )
                    continue
                end = min(end, media_duration)
            if end - start > MIN_SEGMENT_SEC:
                segments.append(Segment(start=start, end=end, label=lbl.title))

        if invert:
            if media_duration is None or media_duration <= 0:
                raise PlanningError("Cannot use --invert without a known media duration.")
            segments = _invert_segments(segments, media_duration)

    if not segments:
        raise PlanningError("Resulting export plan has no non-empty segments.")

    return ExportPlan(
        mode="labels",
        segments=segments,
        warnings=warnings,
        source_description=f"label track {label_track.index} ({label_track.name!r}, {len(labels)} label(s))",
    )


def build_chapters_from_labels(
    label_track: LabelTrackInfo,
    segments: list[Segment],
    total_output_duration: float,
) -> list[Chapter]:
    """Convert an Audacity label track into chapters mapped onto the exported output timeline."""
    labels = sorted(label_track.labels, key=lambda lbl: (lbl.start, lbl.end))
    if not labels or total_output_duration <= MIN_SEGMENT_SEC:
        return []

    spans: list[tuple[float, float, float, float]] = []
    out_cursor = 0.0
    for seg in segments:
        dur = seg.duration
        if dur <= 0.0:
            continue
        tl_start = seg.timeline_start if seg.timeline_start is not None else seg.start
        spans.append((tl_start, tl_start + dur, out_cursor, out_cursor + dur))
        out_cursor += dur

    def map_time(t: float) -> float:
        if not spans:
            return max(0.0, min(t, total_output_duration))
        if t <= spans[0][0]:
            return spans[0][2]
        prev_out_end = spans[0][2]
        for tl0, tl1, out0, out1 in spans:
            if tl0 <= t <= tl1:
                return out0 + (t - tl0)
            if t < tl0:
                return prev_out_end
            prev_out_end = out1
        return total_output_duration

    chapters: list[Chapter] = []
    for idx, lbl in enumerate(labels):
        ch_start = map_time(lbl.start)
        if lbl.is_point:
            ch_end = (
                map_time(labels[idx + 1].start) if idx + 1 < len(labels) else total_output_duration
            )
        else:
            ch_end = map_time(lbl.end)
        if ch_end - ch_start > MIN_SEGMENT_SEC:
            chapters.append(Chapter(start=ch_start, end=ch_end, title=lbl.title))

    return chapters


def build_export_plan(
    project: AudacityProjectInfo,
    *,
    media_duration: float | None = None,
    mode: str = "auto",
    track: str | None = None,
    label_track: str | None = None,
    invert: bool = False,
    preserve_gaps: bool = True,
    codec: str | None = None,
    apply_gain: bool = True,
    include_chapters: bool = False,
) -> ExportPlan:
    """Build a validated stream-copy cut plan from a parsed Audacity project or labels file."""
    warnings: list[str] = []

    if project.has_autosave and not project.used_autosave:
        warnings.append(
            "Project contains an autosave document (unsaved changes in Audacity). "
            "Save in Audacity or pass --autosave to use the autosaved state."
        )

    if mode not in ("auto", "clips", "labels"):
        raise PlanningError(f"Unsupported mode: {mode!r}")

    if include_chapters and mode == "auto" and project.source_kind == "labels_txt":
        if media_duration is None or media_duration <= 0:
            raise PlanningError(
                "--chapters with a labels .txt file requires a known media duration."
            )
        lbl_track = _select_label_track(project, label_track, warnings)
        segments = [Segment(start=0.0, end=media_duration, timeline_start=0.0)]
        chapters = build_chapters_from_labels(lbl_track, segments, media_duration)
        if not chapters:
            raise PlanningError(f"Label track {lbl_track.name!r} produced no valid chapters.")
        return ExportPlan(
            mode="clips",
            segments=segments,
            warnings=warnings,
            source_description=(
                f"full audio + {len(chapters)} chapter(s) from label track {lbl_track.name!r}"
            ),
            chapters=chapters,
        )

    resolved_mode = mode
    if resolved_mode == "auto":
        if project.source_kind == "labels_txt":
            resolved_mode = "labels"
        else:
            has_labels = any(bool(lt.labels) for lt in project.label_tracks)
            audible_waves = [t for t in _audible_wave_tracks(project) if t.clips]
            has_waves = bool(audible_waves)
            if (include_chapters and has_waves) or track is not None:
                resolved_mode = "clips"
            elif label_track is not None or (
                has_labels and (not has_waves or not _has_clip_edits(audible_waves[0]))
            ):
                resolved_mode = "labels"
            elif has_waves:
                resolved_mode = "clips"
                if has_labels:
                    warnings.append(
                        "Project has both edited clips and labels; defaulting to --mode clips. "
                        "Pass --mode labels to cut using the label track, or --chapters to embed "
                        "labels as chapter markers."
                    )
            elif has_labels:
                resolved_mode = "labels"
            else:
                raise PlanningError("Project contains neither audible clips nor labels.")

    if resolved_mode == "clips":
        plan = _plan_from_clips(
            project,
            media_duration,
            track,
            invert,
            preserve_gaps,
            warnings,
            codec=codec,
            apply_gain=apply_gain,
        )
    else:
        plan = _plan_from_labels(project, media_duration, label_track, invert, warnings)

    if include_chapters:
        lbl_track = _select_label_track(project, label_track, plan.warnings)
        plan.chapters = build_chapters_from_labels(lbl_track, plan.segments, plan.total_duration)
        if not plan.chapters:
            plan.warnings.append(
                f"Label track {lbl_track.name!r} had no labels overlapping the exported timeline; "
                "no chapters will be embedded."
            )

    return plan
