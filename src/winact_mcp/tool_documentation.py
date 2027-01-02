"""Agent-facing tool help, attached as descriptive Pydantic metadata only.

Keep behavioral claims next to the registration metadata, not in SDK internals.
Shared parameter text is overridden where legacy tools use the same name with
different semantics. Documentation never changes defaults or validates input.
"""

from __future__ import annotations

from functools import wraps
import inspect
from typing import Annotated, Any, get_args, get_origin

from pydantic import Field
from pydantic.fields import FieldInfo

from .extensions import BUILTIN_EXTENSIONS, FRAME_TOOL_NAMES
from .tools.contracts import ToolHandler


COMPACT_TOOL_DESCRIPTIONS = {
    "active_window": "Read focus. Stop on error; never reuse an earlier target.",
    "window_list": "Find visible windows. Refresh the HWND before any action.",
    "window_activate": "Request focus; recovery needs preview and explicit selection. Reobserve.",
    "control_lease_status": "Read public ownership and expiry; does not renew.",
    "control_lease_release": "Release and clean up. Acknowledge recovery only after manual resolution.",
    "input_status": "Read held inputs, lease and backend status without sending input.",
    "stop_all_input": "Emergency release, including common keys by default. Check remaining inputs.",
    "tap": "One key, 0–60000 ms. Holds require stable focus. Direct calls allow cancellation.",
    "operation_results": "Read scan refs with lease or approved history by operation_id. Never actionable.",
    "operation_status": "Check one frame receipt under the same lease. Unknown never permits replay.",
    "operation_history": "Recent checked receipts for this lease; no images or text.",
    "inspect_item": "Hover and overwrite clipboard up to twice. Trust only usable copies; strict requires PID.",
    "inspect_many": "Ctrl+C up to 576 points in pages. Check usable and retry_indices. Resume on fresh frame.",
    "move_verified": "Single transfer. Use recovery IDs on uncertainty. Never replay pickup.",
    "hover_scan": "Hover without clicks or keys. Prefer strict guards. Check image_status. Direct only.",
    "compare_items": "Compare copies offline. Equal properties cannot identify an instance.",
    "compare_loadouts": "Compare observations offline. Missing evidence stays unknown.",
    "execute_inventory_plan": "Direct dry run by default. Stop on drift. Never replay uncertainty.",
    "cursor_state": "Read cursor evidence. Unknown or occupancy alone never authorizes input.",
    "plan_inventory": "Offline grid sort with temporary moves and conservation checks.",
    "grid_scan": "Read stash or manual inventory occupancy. Inspect changed points.",
    "inventory_diff": "Compare grids. Pixels alone never prove identity.",
    "drag_checked": "One drag. Use camera for a right-button turn with a separate strict HUD guard. Verify the effect.",
    "poe2_currency_status": "Check spend receipt and outcome. Never repeat currency input.",
    "control_lease_acquire": (
        "For an ordinary lease omit enqueue and target fields. For a window use enqueue=true, target_hwnd "
        "and target_pid; when first and free, send only claim_token=data.queue.token in a separate call. "
        "No activation. Keep tokens private. Only the original owner can resume with recovery_token."
    ),
    "observe": (
        "Capture the foreground window or a crop in original pixels. Frame IDs are single-use; "
        "same_as returns no new image. If the target loses focus, expect target_mismatch. No activation."
    ),
    "act_checked": (
        "Click once in physical pixels of the original observe image. For window-relative effects use effect_space=window. "
        "Distinguish input_sent from effect_verified. Never replay on timeout."
    ),
    "observe_regions": (
        "Read named window crops or compare against a landmark baseline. "
        "Returns changed crops or requests fresh evidence. No input ID."
    ),
}


TOOL_DESCRIPTIONS: dict[str, str] = {
    "session_metrics": "Read runtime costs by tool or recover checked-action diagnostics by operation_id under the same lease.",
    "server_info": "List available_tools and input_capabilities for this profile. Availability does not prove delivery.",
    **{tool.name: tool.description for ext in BUILTIN_EXTENSIONS.values() for tool in ext.tools},
    "screenshot": "Capture one desktop, monitor or window frame as an MCP image. Use the returned capture metadata when interpreting coordinates; pixels may contain private application content.",
    "capture_diagnostics": "Inspect capture backend availability and bounded probe results. This may capture a frame; it does not certify every application or capture mode.",
    "uia_snapshot": "Read a bounded structural Windows accessibility tree using optional application/title filters. These nodes do not provide semantic action references; use their bounds with coordinate input, or opt into the ui_* read tools.",
    "click": "Click desktop coordinates, or the current cursor position when coordinates are omitted. Provide x, y and a fresh hwnd for exact window binding. Accessibility name/type selectors are unsupported. Input must be enabled and any required control lease supplied; inspect delivery and verification separately.",
    "drag": "Drag between two desktop pixel positions with bounded movement and held-button cleanup. Input and lease policies apply. dry_run checks preflight without sending the drag; a dispatched drag is not automatically repeated.",
    "hit_test": "Identify the window under a desktop pixel position without sending input. Use it to check the intended target before a coordinate action.",
    "active_window": "Observe current focus without activating a window. If unavailable, inspect reason and stop input; never reuse an earlier target.",
    "type_text": "Send Unicode text to the current keyboard focus, optionally clearing it first. A supplied hwnd is rechecked before input. Enable input and supply the required lease; this does not find or fill a UIA element by name.",
    "hotkey": "Press a key chord in list order and release it after delivery. Input, lease and target checks apply; verification describes observed effects separately from key delivery.",
    "scroll": "Send wheel input at a desktop pixel position in the requested direction. Input, lease and target checks apply; this does not select a semantic scroll container.",
    "key_down": "Press and retain one key until key_up, stop_all_input or lease cleanup. Supply the required control lease; persistent holds on stateless HTTP require a lease even when ordinary input is configured lease-free.",
    "key_up": "Attempt to release one key and update tracked input state. Cleanup remains available when ordinary input is denied; check release errors and remaining held input.",
    "tap": "Press and release one key for 0–60000 ms. Nonzero holds require stable foreground identity. Input and lease policies apply; use a direct call for cancellation.",
    "mouse_move_relative": "Move the pointer by a signed pixel offset. Input, lease and target checks apply; no mouse button is pressed.",
    "input_status": "Read tracked held keys/buttons, public control-lease state and whether an input backend is configured. No input is sent and authorization tokens are not returned.",
    "stop_all_input": "Attempt emergency cleanup of tracked held keys and buttons. By default also sends releases for common keys/buttons; inspect remaining input and release errors instead of assuming cleanup succeeded.",
    "control_lease_acquire": (
        "For an ordinary lease, omit enqueue and target fields. For a window-bound lease, first send "
        "enqueue=true with target_hwnd and target_pid, then send only claim_token=data.queue.token in a separate "
        "call when at the head and control is free. Neither step activates a window. Keep tickets and lease "
        "tokens private; use data.lease.token as control_lease_token for input or renew_token to extend the lease. "
        "For an opted-in pending equipment move, recovery_token rotates the original owner's expired or released lease."
    ),
    "control_lease_release": "Release a control lease and clean up held input, or explicitly acknowledge an already resolved manual recovery using its original token. Neither proves an empty cursor.",
    "control_lease_status": "Read public lease ownership and expiry without disclosing the token. This neither acquires nor renews control.",
    "screen_info": "Read monitor geometry and desktop topology for interpreting capture and input coordinates. Negative desktop coordinates are possible with multiple monitors.",
    "diagnostics_log_status": "Read diagnostic-log availability and public runtime status without exposing local log paths or raw action arguments.",
    "diagnostics_log_tail": "Read a bounded tail of diagnostic events, optionally filtered by action ID or tool. Managed action logs contain projected metadata, not raw UI text or arguments.",
    "diagnostics_export_html": "Write an HTML trace for one action under the configured diagnostic output root. Requires an allowed output location; returns export metadata.",
    "diagnostics_metrics": "Summarize latency and outcome metrics from a bounded diagnostic-log tail. Optional filters select one action or tool.",
    "diagnostics_bundle": "Write a bounded ZIP of diagnostic records and optional eligible evidence files under the configured diagnostic output root.",
    "record_region": "Sample a bounded series of screen frames and return frame metadata. This tool does not return a video or all frame image payloads.",
    "save_screenshot": "Capture a screenshot, optionally save it to an allowed absolute output path, and optionally return bounded image bytes. Saving requires configured output roots.",
    "get_file": "Read one bounded regular file as Base64 from configured allowed roots. File access is denied without roots; UNC paths and symlink/reparse traversal are refused.",
    "sleep": "Wait for a bounded number of seconds. Prefer a condition-specific observation tool when waiting for an application change.",
    "get_clipboard": "Read text from the real Windows clipboard. The returned text is visible to the MCP client and may contain private content.",
    "set_clipboard": "Replace text on the real Windows clipboard when configured policy allows it. This changes the user's clipboard; it does not type or paste into a window.",
    "wait_for_region_change": "Poll a screen region until its pixels change relative to the initial frame or the timeout expires. Read changed and diff_ratio; an ok envelope alone does not mean a change occurred.",
    "color_probe": "Sample an RGB color at a point within a captured frame, or average the frame, and optionally compare it with a target color. This observes pixels without input.",
    "save_template": "Save a captured image region as a named PNG template under the configured template output root. Existing templates are kept unless overwrite is true.",
    "template_match": "Compare a captured frame with a named, local-file or Base64 PNG template and return its score and match location. A successful call can still report matched=false.",
    "wait_for_template": "Poll template matching until matched or the timeout expires. Inspect matched and the last result; an ok envelope alone does not establish a match.",
    "ocr_region": "Extract text from a captured region using the configured optional OCR backend. Returns unavailable when OCR prerequisites are missing; recognized text may contain private content.",
    "batch": "Execute bounded ordered calls to tools exposed by this server profile. Each step uses tool and args, with optional repeat. Nested batch calls are refused; policy, lease and target refusals always stop execution. Results contain filtered metadata and partial receipts, not full child images or file contents.",
    "window_list": "List windows with handles and metadata, optionally filtered by application name, title or visibility. Use a freshly observed hwnd for subsequent window actions.",
    "launch_app": "Launch an explicitly allowed local executable with validated arguments and working directory. Requires configured launch permission and allowlist/roots; it does not accept arbitrary shell commands.",
    "window_activate": "Request foreground for an observed window. Optional recovery: start, preview the target in a WinAct confirmation window, then explicitly select once. Never replays input; observe again.",
    "window_minimize": "Request minimization of an observed window handle. Inspect the returned observation before assuming the window reached the requested state.",
    "window_restore": "Request restoration of an observed minimized or maximized window. Inspect the returned observation for the actual resulting state.",
    "window_maximize": "Request maximization of an observed window handle. Inspect the returned observation for the actual resulting state.",
    "window_foreground": "Request that an observed window become foreground. Windows can refuse focus changes; inspect the returned result before sending keyboard input.",
    "window_close": "Request close once under destructive-action policy. Check request_status, window_state and process_state independently. An unsaved-work dialog or an unknown outcome is not permission to force termination.",
    "list_dir": "List bounded file/directory metadata matching a path or glob within configured allowed roots. Access is denied without roots; this does not return file contents.",
    "get_files_zip": "Read allowed regular files matching a glob and return a bounded ZIP payload. Root containment, file/count/size limits and archive-name collision checks apply; this does not silently return a truncated archive.",
    "uac_inspect": "Inspect a supported Windows Yes/No consent prompt through the separately provisioned UAC broker and obtain an expiring single-use prompt ID. The broker must be explicitly enabled; credential prompts are unsupported.",
    "uac_respond": "Approve or deny one previously inspected UAC consent prompt using its single-use ID. Requires explicit broker configuration, force=true and policy permission; expired or changed prompts are refused.",
}

_PARAMETERS: dict[str, str] = {
    "known_schemas": "Previous tool hash map for this build/profile. Send {} initially to get all help, then merge only changed entries.",
    "operation_id": "Identifier from an earlier operation; never authorizes new input.",
    "auto_lease": "Renew during active scan and release at completion. Requires the original lease token.",
    "retry_only": "Inspect only previously unconfirmed points for this continuation.",
    "export_json": "Return the historical record as JSON without granting any input authority.",
    "action_id": "Opaque action ID returned by an earlier action, used to select its diagnostic events.",
    "app_name": "Application-name filter for window discovery; omit to leave it unrestricted.",
    "args": "Executable arguments as a string or list; validated before launching, not passed to a shell.",
    "automation_id": "Exact, case-sensitive AutomationId filter; omit to leave it unrestricted.",
    "backend": "Requested capture backend; omit to use the configured backend. Availability depends on installed adapters.",
    "button": "Mouse button name, such as left, right or middle.",
    "clear_first": "Send Ctrl+A and Delete to the current keyboard focus before Unicode text input.",
    "clicks": "Number of clicks to deliver; this is an input count, not a retry count.",
    "compact": "Return reduced result metadata while preserving outcome and partial-execution receipts.",
    "control_lease_owner": "Legacy owner label; it does not replace or authorize the required control_lease_token.",
    "control_lease_token": "Token from control_lease_acquire data.lease.token. Required when input lease policy is enabled; keep it private.",
    "cwd": "Optional existing local working directory beneath an allowed launch root.",
    "decision": "Consent response: approve or deny. Only applies to the inspected prompt_id.",
    "depth": "Maximum traversal depth; 0 returns only the root, and the supported maximum is 10.",
    "diff_threshold": "Pixel-change ratio threshold used for visual observation, not permission to repeat an input action.",
    "direction": "Vertical wheel direction: up or down. Horizontal scrolling is unsupported.",
    "dry_run": "Run preflight checks without sending the requested input action.",
    "duration": "Movement duration in seconds; button holds before and after are separate.",
    "duration_ms": "Requested duration in milliseconds.",
    "dx": "Signed horizontal pointer movement in pixels; positive moves right.",
    "dy": "Signed vertical pointer movement in pixels; positive moves down.",
    "end_x": "Drag endpoint horizontal coordinate in virtual desktop pixels.",
    "end_y": "Drag endpoint vertical coordinate in virtual desktop pixels.",
    "expect_region": "Preferred verification crop with left, top, width and height; takes precedence over verify_region.",
    "expected_app": "Expected application name for target checking; use fail_on_mismatch when a mismatch must stop input.",
    "expected_window": "Expected window-title text for target checking; use fail_on_mismatch when a mismatch must stop input.",
    "fail_on_mismatch": "Refuse an application/title mismatch instead of only reporting it, subject to the explicit force policy.",
    "focus_settle_ms": "Delay after target preparation and before action delivery, in milliseconds.",
    "force": "Explicit request allowed only by configured policy; it does not grant missing input permission, a lease, or access to an incorrect explicit hwnd.",
    "glob": "Local file glob under configured allowed roots; UNC paths and escaping matches are refused.",
    "glob_or_dir": "Local directory or glob under configured allowed roots.",
    "hold_after": "Seconds to hold the mouse button after reaching the drag endpoint.",
    "hold_before": "Seconds to hold the mouse button before starting drag movement.",
    "hwnd": "Positive native window handle from a fresh window_list or active_window result; do not reuse it after the window is replaced.",
    "include_dirs": "Include directory metadata along with regular-file entries.",
    "include_files": "Include eligible referenced evidence files in the diagnostic ZIP, subject to its configured root and limits.",
    "include_values": "Opt in to reading non-password values. False leaves values unfetched; protected or unknown-protection values remain unavailable.",
    "input_backend": "Optional configured input backend name; omit to use the runtime default.",
    "interval": "Seconds between repeated clicks within this one call.",
    "interval_ms": "Milliseconds between sampled frames, with a minimum effective interval of 10 ms.",
    "key": "One supported key name, such as enter, escape, ctrl or a.",
    "keys": "Ordered key names forming one chord, for example [\"ctrl\", \"s\"].",
    "limit": "Maximum number of returned entries; the tool also applies its own bounded limit.",
    "lines": "Maximum recent log lines to inspect before producing filtered records or metrics.",
    "max_bytes": "Maximum payload bytes, also bounded by the configured tool limit; larger data is refused rather than silently truncated.",
    "max_chars": "Maximum returned value/text length, from 1 to 4000 characters; inspect value_status for truncation.",
    "max_frames": "Maximum number of sampled frames, independently bounded by duration_ms.",
    "max_nodes": "Maximum visited/returned UIA nodes, from 1 to 500. Hitting a traversal budget makes complete false.",
    "max_total_ms": "Maximum macro execution budget in milliseconds, within the configured script limit.",
    "metric": "Color distance metric: euclidean or per_channel (each channel difference must fit tolerance).",
    "monitor": "Capture-backend monitor index; use screen_info and the backend's reported topology.",
    "move_steps": "Number of intermediate drag movement steps; 0 requests automatic subdivision.",
    "name": "Exact, case-sensitive UIA Name filter; omit to leave it unrestricted.",
    "ocr_backend_name": "Optional OCR backend name; omit to use the configured/default OCR backend.",
    "overwrite": "Allow replacing an existing regular template PNG; false keeps the existing file.",
    "owner": "Human-readable lease owner label; authorization uses the token, not this label.",
    "parent_ref": "Temporary ref returned by ui_snapshot/ui_find for the same hwnd, restricting traversal to that subtree. Re-observe if stale.",
    "path": "Local absolute path within the configured roots for this operation.",
    "point": "Frame-local pixel point [x, y] or {x, y}, clamped to the captured frame's bounds; omit to average its RGB channels.",
    "poll_interval": "Seconds between observations; this does not repeat an input action.",
    "poll_interval_ms": "Milliseconds between observations; this does not repeat an input action.",
    "post_settle_ms": "Delay after input delivery and before result observation, in milliseconds.",
    "profile": "Optional configured macro profile; this is not the server's --tool-profile discovery setting.",
    "prompt_id": "Unexpired single-use identifier from uac_inspect; do not construct it or reuse it after a response.",
    "recursive": "Allow recursive glob/directory traversal within the configured roots and bounds.",
    "ref": "Temporary element ref from ui_snapshot or ui_find in this worker generation; re-observe on stale_uia_ref.",
    "region": "Capture rectangle with left, top, width and height in pixels; width and height must be positive.",
    "release_common": "Also send releases for common keys/buttons, even if not tracked; false limits cleanup to tracked input.",
    "release_on_error": "Request cleanup of held input when the macro fails; lease expiry still requires cleanup.",
    "request": "Task instructions for the configured UFO adapter, at most 8000 characters.",
    "require_control_lease": "Require a valid input lease for this call. False cannot disable a lease requirement configured by the server.",
    "retries": "Legacy requested retry count retained in receipts; input mutations are dispatched once and are not automatically replayed.",
    "retry_interval_ms": "Legacy requested retry interval in milliseconds; it does not enable replay of input mutations.",
    "return_bytes": "Include bounded screenshot bytes in the response in addition to metadata.",
    "rgb": "Optional target color [r, g, b] with channels from 0 to 255; omit to sample without comparing.",
    "save_after": "Save post-drag capture evidence when an allowed capture output root is configured.",
    "save_before": "Save pre-drag capture evidence when an allowed capture output root is configured.",
    "scene_threshold": "Visual scene-change threshold used by action verification, separate from input delivery.",
    "seconds": "Wait duration in seconds; the tool applies a bounded non-negative duration.",
    "start_x": "Drag start horizontal coordinate in virtual desktop pixels.",
    "start_y": "Drag start vertical coordinate in virtual desktop pixels.",
    "steps": "Ordered step objects; see this tool's description for the supported operation format.",
    "stop_on_error": "Stop after an ordinary failed step. Policy, lease and target refusals stop the batch even when false.",
    "tag": "Optional label attached to capture evidence metadata; do not include private content.",
    "target": "Optional backend-specific capture target, for example a window handle or a mapping with hwnd; omit for the configured desktop target.",
    "task": "Optional nonblank task label for the UFO adapter, at most 128 characters; generated when omitted.",
    "template_id": "Name of a template in the configured template directory; not an arbitrary filesystem path.",
    "template_png_b64": "Optional Base64-encoded PNG template; takes precedence over path and template_id and is size limited.",
    "template_png_path": "Optional PNG path within configured template roots; used when no Base64 template is supplied.",
    "text": "Text to send; its content may be visible to the target application and MCP client.",
    "threshold": "Minimum template-match score for matched=true; omit to use the matching default.",
    "tick_ms": "Optional delay between macro operations, in milliseconds; also the default tap hold when a step omits duration_ms.",
    "timeout": "Maximum waiting duration in seconds.",
    "timeout_ms": "Maximum waiting duration in milliseconds.",
    "token": "Private authorization token returned by control_lease_acquire.",
    "tolerance": "Maximum accepted color distance under the selected metric.",
    "tool": "Exact tool name used to filter diagnostic events; omit for all tools.",
    "ttl_ms": "Requested control-lease lifetime in milliseconds; acquire a new lease after expiry.",
    "verify": "Request observed postconditions when supported. True requires verification; false disables optional verification, not target or policy checks.",
    "verify_condition": "Structured visual postcondition for the action engine, such as {kind: changed}; no input replay is implied.",
    "verify_region": "Verification crop with left, top, width and height; used when expect_region is absent.",
    "verify_transition": "After an observed title or foreground-window change, check the destination HWND, PID and a positive pixel signature in destination window coordinates. This does not prove input success or authorize more input; use a fresh observe before acting again.",
    "visible_only": "Limit discovery to visible windows when true.",
    "window_title": "Window-title filter for discovery; omit to leave it unrestricted.",
    "x": "Horizontal coordinate in virtual desktop pixels; negative values can occur on monitors left of the primary.",
    "y": "Vertical coordinate in virtual desktop pixels; negative values can occur on monitors above the primary.",
}

_OVERRIDES: dict[str, dict[str, str]] = {
    **dict.fromkeys((tool.name for tool in BUILTIN_EXTENSIONS["semantic_actions"].tools), {
        "hwnd": "Exact foreground window that owns the retained UIA reference.",
        "pid": "Expected foreground process ID, required even if the window handle is unchanged.",
        "value": "Desired plain text for fill or boolean for toggle. Omit for selection. Never pass credentials.",
        "pattern": "Compare the current value, selection or toggle state of this retained element.",
        "postcondition": "Independent retained reference and desired state to verify after invoking once.",
    }),
    **dict.fromkeys((tool.name for tool in BUILTIN_EXTENSIONS["gw2"].tools), {
        "pid": "Expected GW2 process ID, not the overlay PID.",
        "region": "Window-relative crop for all three supervised turn samples.",
        "camera_mode": "Current camera mode; start a new trial after changing modes.",
        "method": "Method used by the operator between samples. No gesture is issued.",
        "phase": "Sample before the turn, after it, then after one forward step.",
        "requested_deg": "Signed target angle from +Z toward +X.",
        "trial_id": "Omit initially; reuse the returned trial ID for the next two phases.",
        "confirm": "Explicitly request the allowlisted Steam launch. Never relaunch an uncertain attempt.",
        "request": "Manual trail recording command, or a bounded import of exported route JSON.",
        "name": "Destination name to match in recorded routes.",
        "target_type": "Recorded boss, vendor or other destination.",
        "route_id": "Recording identifier returned by gw2_route_record.",
        "section_index": "Zero-based continuous section. Never bridge a loading gap.",
        "off_trail_m": "Deviation in metres beyond which to suggest returning to the trail.",
        "arrival_radius_m": "Maximum horizontal arrival distance in metres.",
        "arrival_height_m": "Maximum absolute height difference in metres.",
        "screen_evidence": "Optional leased OCR regions for an NPC and prompt or event status.",
        "obstacle_view": "Optional leased, calibrated view of a known obstacle. Stand still at the recorded map position and heading.",
        "format": "Blish HUD marker pack or JSON for reimport.",
        "layouts": "Native window and UI-scale calibrations with independent HUD and minimap signatures.",
        "language": "Local OCR language for HUD text.",
        "include_frame": "Include the game window image. May contain private UI text.",
        "destination": "Specific ready-state marker, optional occlusion marker and expected map.",
        "return_on_loading": "Report a loading screen immediately instead of waiting for readiness.",
        "poll_ms": "Delay between fresh, read-only samples in milliseconds.",
        "layout": "Current panel and field rectangles in window-relative native pixels.",
        "compare_to": "One-use review_id from the same operation and intent within 60 seconds.",
        "item": "Exact displayed item name, including rank if present.",
        "quantity": "Intended number of items; verify against visible offer tiers.",
        "max_unit_copper": "Maximum authorized price per item in copper.",
        "max_total_copper": "Maximum authorized total in copper.",
        "equipment": "Exact target equipment name.",
        "upgrade": "Exact upgrade name. Hover does not select a slot.",
        "mode": "Expected active bank or equipment view.",
        "source_item": "Item expected in the source slot after the move.",
        "expected_slot": "Exact selected equipment slot label.",
        "expected_template": "Expected active equipment template.",
        "expected_filter": "Expected inventory filter or category.",
    }),
    "observe": {
        "hwnd": "Required foreground handle from active_window. The tool never activates another window.",
        "ttl_seconds": "Single-use lifetime, 1–120 seconds. Does not extend a control lease.",
        "image_format": "PNG, JPEG or WebP. Verification always uses the original pixels.",
        "jpeg_quality": "JPEG encoding quality, 1–100.",
        "compact": "Return the frame ID and geometry without transferring an image.",
        "region": "Optional window-relative rectangle in physical pixels. Defaults to the visible window bounds.",
    },
    **{name: {
        "frame_id": "Single-use observe ID, or the pick continuation for place. Obtain a new observation after any refusal.",
        "control_lease_token": "Required active token from control_lease_acquire data.lease.token, even when ordinary input is lease-free. Keep it private.",
        "guard": ("Stable, distinguishing region in the original observe image; choose a noninteractive area."
                  if name == "act_checked" else
                  "Stable frame-relative rectangle. Scans may park the pointer at its center; choose a noninteractive area clear of tooltips."),
        "guard_mode": "strict checks pixels; relaxed warns (hover_scan still checks its guard); off skips pixel guards. Window and lease checks always apply.",
        "ctrl": "Include Ctrl in the native mouse input batch.",
        "shift": "Include Shift in the native mouse input batch.",
        "alt": "Include Alt in the native click batch.",
        "button": "Mouse button: left, right or middle.",
        "return_frame": "Return a new single-use frame_id for the original region and, unless compact, its screenshot.",
        "image_format": "PNG, JPEG or WebP for returned evidence, not guard pixels.",
        "jpeg_quality": "JPEG encoding quality, 1–100.",
        "require_tooltip_match": "False allows fresh parsed text without OCR or a repeat. Foreign owners and strict server policy still block.",
        "actions": "1–12 click, check_state, wait, scroll, keypress, type_text or drag objects. Use when before input and verify_state after it. skip_if_satisfied requires both. No combat, purchases, irreversible confirmations or automatic retries.",
        "stop_on_error": "False may continue past an unmet visual effect unless require_effect is set. Never ignores target loss.",
        "require_effect": "Require effect on every input step before starting. Stop on the first unverified step, even with stop_on_error=false.",
        "effect_space": "frame uses image pixels. window uses the same foreground window's top left, even outside a crop.",
        "steps": "1–30 wheel notches.",
        "interval_ms": "Delay between wheel notches, 0–1000 ms.",
        "direction": "Wheel direction: up, down, left or right.",
        "modifiers": ("Hold distinct ctrl, shift, alt keys across the drag and its edge waits. Requires SendInput."
                      if name == "drag_checked" else "Distinct modifiers: ctrl, shift, alt."),
        "motion": "Absolute pixels; relative counts with strict start guard; camera counts with right button, no modifiers and separate strict HUD guard.",
        "forward_ms": "Camera only: hold W after turning, before releasing right mouse. No heading check between. Turn + walk <= 5000 ms.",
        "poe2_stash_source": "Rebind Ctrl-click to a visible stash cell and title on a fresh PoE 2 frame.",
        "stash_binding": "Revalidate the current stash panel and endpoint before pickup.",
        "click_frame_id": "Omit for the armed baseline. After the click use that original frame ID, never a retry.",
        **({"layout": "Frame-relative item title, counts and calibrated armed/clear evidence."}
           if name == "poe2_currency_status" else {}),
        "modifier_lead_ms": "Wait after the last modifier-down before mouse-down; ignored without modifiers.",
        "modifier_tail_ms": "Wait after mouse-up before releasing modifiers; ignored without modifiers.",
        "key": "Physical scan code: letter, digit, F1–F12, Esc, Enter, Tab, Space, Backspace, Delete, arrows, Home, End, PageUp or PageDown.",
        "method": "unicode sends UTF-16 directly. clipboard overwrites the clipboard and sends Ctrl+V.",
        "clear_first": "Select existing content with Ctrl+A before typing. No Enter is appended.",
        "text": "One line, up to 4096 characters; never enter secrets.",
        "limit": "Points in one page, 1–50 (default 20).",
        "x": "Zero-based horizontal pixel in the original observe image.",
        "y": "Zero-based vertical pixel in the original observe image.",
        "effect": "Result rectangle relative to effect_space. Choose a small area that identifies the expected result.",
        "rgb": "Optional expected RGB at the effect rectangle center. Otherwise require a visible change in that rectangle.",
        "mode": "drag sends one drag; pick stops before place. Direct poe2 checks both descriptions. recover takes a PoE pickup continuation and never picks up again.",
        "expected_fingerprint": "For poe2 only: SHA-256 from the confirmed source row. A mismatch prevents pickup.",
        "guards": "Up to seven extra independent stable rectangles. Include the selected tab and a noninteractive heading outside the grid.",
        "resume_id": "Last inspect_many checkpoint. Requires the same point list, guard regions and grid pixels on a fresh frame. Does not authorize input.",
        "retry_only": "With resume_id, inspect only previously unsuccessful indices. Does not advance past unvisited points.",
        "source": "Frame-relative rectangle enclosing the entire source footprint. Use identical rectangles for pick and place.",
        "destination": "Same-size, non-overlapping frame-relative destination footprint.",
        "empty_reference": "Separate known-empty footprint. In PoE2 one empty cell can verify each tile of a larger destination. Outer rulings are excluded.",
        "compact": "Omit raw text and images. Read confirmed descriptions with operation_results and refs.",
        "timeout_ms": "Observation budget in milliseconds (0–5000). Never retries input.",
        "points": ("1–576" if name == "inspect_many" else "1–20") + " objects with unique ASCII id and original frame-relative x, y in pixels, in scan order." + (
            " Use [] only with reuse_points=true and resume_id." if name == "inspect_many" else ""
        ),
        "start_index": "Zero-based index in the full list. Use next_index with a fresh matching observation after saving this page.",
        "cursor_probe": "Separate empty footprint for visual cursor checks. Use the same probe for pick and place.",
        "empty_positions": (
            "Optional earlier, human-confirmed empty source, destination and probe at the same positions. "
            "Direct poe2 only; requires the full footprints, same active lease and expected_fingerprint."
        ),
        "delay_ms": "Initial tooltip settle delay per point, 0–1500 ms. Use a timeout greater than this delay.",
        "columns": "Number of columns on the labelled contact sheet, 1–5.",
        "capture_tooltips": "Also capture stable tooltip images. Text and image status are independent.",
        "allow_ownerless": "Direct PoE 2 calls can corroborate a fresh NULL-owner item by repeat copy or tooltip. Check usable. False requires matching PID; strict server policy always wins.",
        "start": "Start point {x,y} in frame pixels." if name == "drag_checked" else "Drag start [x,y] in frame pixels.",
        "end": "End point {x,y} in frame pixels." if name == "drag_checked" else "Drag end [x,y] in frame pixels.",
        "landmarks": "Two distinct textured, non-overlapping frame rectangles, each 3–128 pixels per side and outside the guard.",
    } for name in FRAME_TOOL_NAMES if name != "observe"},
    "observe_regions": {
        "hwnd": "Exact foreground window handle. No activation or input is attempted.",
        "regions": "One to 16 named rectangles in window-relative physical pixels. Omit on compare_to to reuse them.",
        "landmarks": "IDs of stable named crops identifying the panel/tab. Returns a visual baseline and capture_id. Inspect it before comparing. Single foreground window only.",
        "compare_to": "capture_id from a baseline with landmarks, valid 30 seconds. Reuses its regions on the same foreground HWND, PID and geometry. Exact pixels only; changed landmarks require a fresh visual observation. Never authorizes input.",
    },
    **{name: {
        "frame_id": "Original observe frame ID used to start the scan on this server.",
        "control_lease_token": "The same active lease token that authorized the scan.",
        "offset": "Zero-based first result index. Follow next_offset for subsequent pages.",
        "ref": "Optional text_ref or image_ref from a result row to retrieve one full copy or crop instead of a page.",
        "refs": "One to twenty distinct confirmed text references. Do not combine with ref or a page offset.",
    } for name in ("operation_cancel", "operation_results")},
    "cursor_state": {
        "keep_socket_diagnostic": "Keep only the confirmed socket interior in local memory for up to 60 seconds; retrieve via operation_results.",
        "frame_id": "Unspent PoE pickup continuation or unused observation. Does not consume it.",
        "source": "Original item footprint on an observation, or the vacated 1×1 source in gem_motion. Omit on a continuation.",
        "empty_reference": "Independent empty cell or footprint on an observation. Omit on a continuation.",
        "calibrate_empty": "Optional human-attested empty cursor and probe before hovering. Returns a one-shot calibration.",
        "verify_empty": "Check the same calibrated position on a fresh frame. Requires human confirmation of pointer-only motion.",
    },
    "execute_inventory_plan": {
        "frame_id": "Current unused stash observation; cancel by this ID and the same lease.",
        "grid": "Measured 12x12 or 24x24 grid from grid_scan.",
        "footprints": "Every instance on this tab, with its unique id, one-based position and cell dimensions.",
        "sort_items": "One verified record per id, with class, required level and fingerprint.",
        "empty_cells": "Explicitly confirmed empty cells in this grid.",
        "empty_reference": "One independent confirmed empty cell on this tab.",
        "guard": "Stable noninteractive evidence of the selected tab, outside the grid.",
        "dry_run": "True previews without input. False explicitly authorizes verified transfers in this tab.",
        "resume_id": "Checkpoint returned by an interrupted plan. Supply a fresh frame and the original inputs.",
    },
    "inventory_move_journal": {
        "offset": "Zero-based offset in this lease's movement journal.",
    },
    "grid_scan": {
        "frame_id": "Current unused observation ID; this analysis does not consume it or send input.",
        "region": "Omit for automatic visual calibration. Manual outer grid bounds require size.",
        "size": "12 or 24. Omit to detect; when supplied without region, require this size.",
        "empty_reference": "One known-empty full cell. The 12x5 map without outline_rgb is a visual estimate, not permission to move.",
        "rows": "Manual inventory only: use 5 with size 12 and region. Otherwise defaults to size.",
        "track_changes": "Return a short-lived snapshot_id and changed_points usable by inspect_many.",
        "since_id": "Compare to a grid_scan snapshot_id with identical geometry; expires in 120 seconds. Does not validate item identity.",
        "outline_rgb": "For footprint detection only: complete inner border RGB. Requires empty_reference.",
    },
    "operation_status": {
        "frame_id": "ID submitted with the checked action, including the continuation ID for place. Not the operation ID.",
        "control_lease_token": "Original active control lease token. Keep it private.",
    },
    "click": {
        "element_name": "Unsupported legacy selector: omit or pass null/empty. A non-empty value returns unsupported_selector without clicking.",
        "control_type": "Unsupported legacy selector: omit or pass null/empty. Use ui_find for semantic observation, not this click selector.",
        "hwnd": "Exact fresh window handle to bind this click to; requires both x and y. Window mismatch is refused even with force=true.",
        "x": "Horizontal virtual desktop pixel coordinate. Omit coordinates only for a cursor-position click without hwnd.",
        "y": "Vertical virtual desktop pixel coordinate. Omit coordinates only for a cursor-position click without hwnd.",
    },
    "scroll": {"clicks": "Number of wheel notches to send at x,y in the requested direction."},
    "type_text": {"method": "Legacy compatibility argument; the current implementation always uses Unicode input."},
    "control_lease_acquire": {
        "force": "Request replacing an existing lease. Requires permission and successful cleanup.",
        "renew_token": "Extend this active lease without replacing it. Never combine with force.",
    },
    "control_lease_release": {
        "owner": "Legacy descriptive label; it is ignored for authorization. Supply token or use the explicitly permitted force path.",
        "force": "Request the explicit policy-controlled release path without a matching token; cleanup must still succeed.",
    },
    "batch": {
        "steps": "Ordered objects {tool, args, repeat?}; args is an object and repeat defaults to 1. Only this profile's tools are callable; batch cannot call itself. At most 250 expanded calls.",
        "profile": "Legacy profile forwarded to child calls that omit profile; ordinary input tools ignore it. This cannot expose tools hidden by --tool-profile.",
    },
    "play_script": {"steps": "Ordered macro objects, for example {op: tap, key: enter, duration_ms: 50} or {op: sleep, ms: 100}. down/up hold/release a key or button. This is not the batch {tool,args} format."},
    "ufo_run": {
        "backend": "UFO adapter backend: uia, omniparser or hybrid; this does not select the screenshot backend.",
        "timeout": "Adapter timeout in whole seconds, greater than 0 and at most 3600.",
    },
    "launch_app": {
        "target": "Absolute local executable path allowed by configured launch targets/roots; not a shell command or URL.",
        "force": "Explicit opt-in used by the require_force launch policy. It never overrides deny policy, executable allowlists or allowed roots.",
    },
    "window_close": {"force": "Explicit opt-in used by the require_force close policy. It never overrides deny policy or proves the window closed."},
    "uac_respond": {"force": "Must be true for a response; broker configuration, policy permission and a current single-use prompt_id are still required."},
    "save_screenshot": {"path": "Optional absolute file path within configured screenshot output roots. Omit to capture without writing a file."},
    "ui_find": {
        "control_type": "Exact, case-sensitive role spelling returned by ui_snapshot, such as button or edit; combined with the other supplied filters.",
        "limit": "Maximum returned matches, from 1 to 500; traversal can end earlier on another budget. Check complete and reasons.",
    },
}

_IGNORED: dict[str, frozenset[str]] = {
    "click": frozenset({"app_name", "window_title", "activate", "foreground", "profile"}),
    "drag": frozenset({"app_name", "window_title", "activate", "profile"}),
    "type_text": frozenset({"app_name", "foreground", "profile"}),
    **{name: frozenset({"profile"}) for name in (
        "hotkey", "scroll", "key_down", "key_up", "tap", "mouse_move_relative", "stop_all_input",
    )},
    **{name: frozenset({"backend"}) for name in (
        "color_probe", "save_template", "template_match", "wait_for_template", "ocr_region",
    )},
}


def parameter_description(tool: str, parameter: str) -> str | None:
    """Describe a known public parameter without inventing custom-handler help."""
    if parameter in _IGNORED.get(tool, ()):
        if parameter in {"app_name", "window_title", "activate", "foreground"}:
            return "Legacy compatibility argument; ignored. Activate the intended window separately and use supported target guards."
        if parameter == "backend":
            return "Legacy compatibility argument; ignored by this tool. It uses the runtime's configured capture adapter."
        return "Legacy compatibility argument; ignored by this tool. It does not change server configuration or --tool-profile."
    return _OVERRIDES.get(tool, {}).get(parameter, _PARAMETERS.get(parameter))


def document_handler(tool: str, handler: ToolHandler) -> ToolHandler:
    """Return a private wrapper with help-only annotations and unchanged calls."""
    signature = inspect.signature(handler, eval_str=True)
    parameters = []
    for parameter in signature.parameters.values():
        description = parameter_description(tool, parameter.name)
        # Pydantic otherwise places Optional[Annotated[T, Field(...)]] help
        # only on a nested anyOf arm, invisible to discovery clients.
        if not description and type(None) in get_args(parameter.annotation):
            description = next((
                meta.description for arm in get_args(parameter.annotation)
                if get_origin(arm) is Annotated for meta in get_args(arm)[1:]
                if isinstance(meta, FieldInfo) and meta.description
            ), None)
        if description is not None and parameter.annotation is not inspect.Parameter.empty:
            parameter = parameter.replace(
                annotation=Annotated[parameter.annotation, Field(description=description)],
            )
        parameters.append(parameter)

    if inspect.iscoroutinefunction(handler):
        @wraps(handler)
        async def asynchronous(*args: Any, **kwargs: Any) -> Any:
            return await handler(*args, **kwargs)
        wrapped: ToolHandler = asynchronous
    else:
        @wraps(handler)
        def synchronous(*args: Any, **kwargs: Any) -> Any:
            return handler(*args, **kwargs)
        wrapped = synchronous
    # Resolving before wrapping keeps forward annotations in the handler's own
    # namespace. Preserve the return type and bound context omission exactly.
    setattr(wrapped, "__signature__", signature.replace(parameters=parameters))
    return wrapped
