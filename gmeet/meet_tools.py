"""
Google Meet MCP Tools

Provides MCP tools for the Google Meet REST API v2 — specifically creating
pre-configured meeting *spaces* (quick access, auto-recording, auto-transcription)
that can then be attached to a Google Calendar event.

Why this exists: these settings live in the Meet API's SpaceConfig, NOT in the
Calendar API. Calendar's own `add_google_meet` only mints a default, unconfigured
Meet link. To ship a meeting that auto-admits everyone and auto-records/transcribes,
you must create the space here first, then attach the returned `conference_data`
payload to a calendar event (calendar `create_event` accepts a raw `conference_data`
pass-through and sets conferenceDataVersion=1 for you).

Note on transcript language: the Meet API has no language field. The transcript is
generated in the meeting host's Meet UI language. To get Spanish transcripts, the host
sets Meet -> Settings -> Language -> Español once (account-wide).

Note on update_meet_space ownership: `spaces.patch` only succeeds on spaces THIS app
created via `spaces.create`. Reading any accessible space works, but patching a space that
Google Calendar / Gemini minted (the default "add Google Meet" link) returns HTTP 403
"Permission denied on resource Space". To standardize a Calendar-native meeting, create a
fresh space here and swap it onto the event's `conferenceData` (Calendar events.patch,
conferenceDataVersion=1) — changing only the conference does not reset attendee RSVPs.
"""

import json
import logging
import re

import asyncio

from auth.service_decorator import require_google_service
from core.utils import handle_http_errors
from core.server import server

from mcp.types import ToolAnnotations

logger = logging.getLogger(__name__)


def _build_conference_data(meeting_uri: str, meeting_code: str) -> dict:
    """Build a Calendar ``conferenceData`` block referencing an existing Meet space.

    Pass this straight to the calendar ``create_event`` tool's ``conference_data``
    argument so the event's "Join with Google Meet" button points at the configured
    space (and therefore inherits its access/recording/transcription settings).
    """
    return {
        "conferenceId": meeting_code,
        "conferenceSolution": {
            "key": {"type": "hangoutsMeet"},
            "name": "Google Meet",
        },
        "entryPoints": [
            {
                "entryPointType": "video",
                "uri": meeting_uri,
                "label": meeting_code,
            }
        ],
    }


def _normalize_space_name(space: str) -> str:
    """Accept a meeting code, space id, full ``spaces/...`` name, or a
    ``meet.google.com/xxx-yyyy-zzz`` URL and return the ``spaces/{id}`` form
    the Meet API expects."""
    space = space.strip()
    if space.startswith("spaces/"):
        return space
    # Pull the code out of a full Meet URL if one was passed.
    match = re.search(r"meet\.google\.com/([a-z0-9-]+)", space, re.IGNORECASE)
    if match:
        space = match.group(1)
    return f"spaces/{space}"


@server.tool(
    title="Get Google Meet Space",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors("get_meet_space", is_read_only=True, service_type="meet")
@require_google_service("meet", "meet_readonly")
async def get_meet_space(
    service,
    user_google_email: str,
    space: str,
) -> str:
    """
    Retrieves the configuration of an existing Google Meet space.

    Use this to inspect what settings a meeting actually has — e.g. to verify a
    manually-configured event's access type, auto-recording, and auto-transcription.

    Args:
        user_google_email (str): The user's Google email address. Required.
        space (str): The space to read. Accepts a meeting code ("abc-defg-hij"),
            a full Meet URL ("https://meet.google.com/abc-defg-hij"), a space id,
            or a "spaces/{id}" resource name.

    Returns:
        str: The space's meeting URI and its SpaceConfig (access type, moderation,
             and artifact settings for recording / transcription / smart notes).
             Note: config fields are only populated for spaces the caller owns/manages,
             and reflect settings the Meet API surfaces (some in-call toggles may not appear).
    """
    name = _normalize_space_name(space)
    logger.info(f"[get_meet_space] Invoked. Email: '{user_google_email}', space='{name}'")

    space_obj = await asyncio.to_thread(
        lambda: service.spaces().get(name=name).execute()
    )

    config = space_obj.get("config", {}) or {}
    artifacts = config.get("artifactConfig", {}) or {}

    def artifact(key, sub):
        return (artifacts.get(key, {}) or {}).get(sub, "UNSET")

    return (
        f"Google Meet space for {user_google_email}:\n"
        f"- Resource: {space_obj.get('name', '')}\n"
        f"- Meeting link: {space_obj.get('meetingUri', '')}\n"
        f"- Meeting code: {space_obj.get('meetingCode', '')}\n"
        f"- Access type: {config.get('accessType', 'UNSET')}\n"
        f"- Moderation: {config.get('moderation', 'UNSET')}\n"
        f"- Auto-record: {artifact('recordingConfig', 'autoRecordingGeneration')}\n"
        f"- Auto-transcribe: {artifact('transcriptionConfig', 'autoTranscriptionGeneration')}\n"
        f"- Auto smart notes: {artifact('smartNotesConfig', 'autoSmartNotesGeneration')}\n\n"
        f"Raw config: {json.dumps(config)}"
    )


@server.tool(
    title="Update Google Meet Space",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors("update_meet_space", service_type="meet")
@require_google_service("meet", "meet_settings")
async def update_meet_space(
    service,
    user_google_email: str,
    space: str,
    access_type: str = None,
    auto_record: bool = None,
    auto_transcribe: bool = None,
    auto_smart_notes: bool = None,
) -> str:
    """
    Patches the settings of an EXISTING Google Meet space (Meet API v2 spaces.patch).

    Use this to bring an already-created meeting up to Demian's standard when it was made
    some other way (plain Calendar link, Gemini-default space) and came out non-compliant —
    e.g. flipping accessType TRUSTED->OPEN and auto-record OFF->ON. Only the arguments you
    pass are changed; anything left as None is untouched (partial update via updateMask).

    Requires the `meetings.space.settings` scope, which also lets you patch spaces this app
    did not create. First-time use may prompt an OAuth re-consent for that scope.

    Args:
        user_google_email (str): The user's Google email address. Required.
        space (str): The space to patch. Accepts a meeting code ("abc-defg-hij"),
            a full Meet URL, a space id, or a "spaces/{id}" resource name.
        access_type (str): New access type — "OPEN", "TRUSTED", or "RESTRICTED". None = leave as-is.
        auto_record (bool): New auto-record state. None = leave as-is.
        auto_transcribe (bool): New auto-transcribe state. None = leave as-is.
        auto_smart_notes (bool): New auto "take notes for me" state. None = leave as-is.

    Returns:
        str: The fields that were changed and the space's resulting config.
    """
    name = _normalize_space_name(space)
    on_off = lambda flag: "ON" if flag else "OFF"

    config = {}
    artifact_config = {}
    update_mask = []

    if access_type is not None:
        config["accessType"] = access_type
        update_mask.append("config.accessType")
    if auto_record is not None:
        artifact_config["recordingConfig"] = {"autoRecordingGeneration": on_off(auto_record)}
        update_mask.append("config.artifactConfig.recordingConfig.autoRecordingGeneration")
    if auto_transcribe is not None:
        artifact_config["transcriptionConfig"] = {
            "autoTranscriptionGeneration": on_off(auto_transcribe)
        }
        update_mask.append(
            "config.artifactConfig.transcriptionConfig.autoTranscriptionGeneration"
        )
    if auto_smart_notes is not None:
        artifact_config["smartNotesConfig"] = {
            "autoSmartNotesGeneration": on_off(auto_smart_notes)
        }
        update_mask.append(
            "config.artifactConfig.smartNotesConfig.autoSmartNotesGeneration"
        )

    if not update_mask:
        return (
            "update_meet_space: nothing to do — pass at least one of access_type, "
            "auto_record, auto_transcribe, auto_smart_notes."
        )

    if artifact_config:
        config["artifactConfig"] = artifact_config
    body = {"config": config}
    mask = ",".join(update_mask)

    logger.info(
        f"[update_meet_space] Invoked. Email: '{user_google_email}', space='{name}', "
        f"updateMask='{mask}'"
    )

    space_obj = await asyncio.to_thread(
        lambda: service.spaces().patch(name=name, updateMask=mask, body=body).execute()
    )

    new_config = space_obj.get("config", {}) or {}
    artifacts = new_config.get("artifactConfig", {}) or {}

    def artifact(key, sub):
        return (artifacts.get(key, {}) or {}).get(sub, "UNSET")

    return (
        f"Patched Google Meet space for {user_google_email}:\n"
        f"- Resource: {space_obj.get('name', '')}\n"
        f"- Meeting code: {space_obj.get('meetingCode', '')}\n"
        f"- Changed fields: {mask}\n"
        f"- Now — Access: {new_config.get('accessType', 'UNSET')} | "
        f"Auto-record: {artifact('recordingConfig', 'autoRecordingGeneration')} | "
        f"Auto-transcribe: {artifact('transcriptionConfig', 'autoTranscriptionGeneration')} | "
        f"Auto smart notes: {artifact('smartNotesConfig', 'autoSmartNotesGeneration')}\n\n"
        f"Raw config: {json.dumps(new_config)}"
    )


@server.tool(
    title="Create Google Meet Space",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@handle_http_errors("create_meet_space", service_type="meet")
@require_google_service("meet", "meet_create")
async def create_meet_space(
    service,
    user_google_email: str,
    access_type: str = "OPEN",
    auto_record: bool = True,
    auto_transcribe: bool = True,
    auto_smart_notes: bool = True,
) -> str:
    """
    Creates a pre-configured Google Meet space and returns a conference_data payload
    ready to attach to a calendar event.

    Defaults implement Demian's meeting standard: everyone joins directly (no knocking),
    the meeting is auto-recorded, auto-transcribed, and Gemini "take notes for me" is on
    so every session yields the full AI artifact set (recording + transcript + notes).

    Args:
        user_google_email (str): The user's Google email address. Required.
        access_type (str): Who can join without knocking. One of:
            "OPEN" (anyone with the link joins directly — default),
            "TRUSTED" (people in the org / invited join directly, others knock),
            "RESTRICTED" (only invited join; everyone else knocks).
        auto_record (bool): Auto-record when someone with recording privilege joins. Default True.
        auto_transcribe (bool): Auto-transcribe when someone with the privilege joins. Default True.
            Transcript language follows the host's Meet UI language (not set here).
        auto_smart_notes (bool): Auto Gemini "take notes for me". Default True. Notes are
            generated and sent to the meeting host after the call; sharing them onward to
            participants is not an API setting (see module note).

    Returns:
        str: The new space's meeting URI, meeting code, resource name, applied config,
             and a ready-to-use conference_data JSON block for calendar create_event.
    """
    logger.info(
        f"[create_meet_space] Invoked. Email: '{user_google_email}', access={access_type}, "
        f"record={auto_record}, transcribe={auto_transcribe}, smart_notes={auto_smart_notes}"
    )

    on_off = lambda flag: "ON" if flag else "OFF"
    body = {
        "config": {
            "accessType": access_type,
            "artifactConfig": {
                "recordingConfig": {"autoRecordingGeneration": on_off(auto_record)},
                "transcriptionConfig": {
                    "autoTranscriptionGeneration": on_off(auto_transcribe)
                },
                "smartNotesConfig": {
                    "autoSmartNotesGeneration": on_off(auto_smart_notes)
                },
            },
        }
    }

    space = await asyncio.to_thread(
        lambda: service.spaces().create(body=body).execute()
    )

    meeting_uri = space.get("meetingUri", "")
    meeting_code = space.get("meetingCode", "")
    space_name = space.get("name", "")

    conference_data = _build_conference_data(meeting_uri, meeting_code)

    logger.info(
        f"[create_meet_space] Created {space_name} ({meeting_uri}) for {user_google_email}."
    )

    return (
        f"Created Google Meet space for {user_google_email}:\n"
        f"- Meeting link: {meeting_uri}\n"
        f"- Meeting code: {meeting_code}\n"
        f"- Space resource: {space_name}\n"
        f"- Access: {access_type} | Auto-record: {on_off(auto_record)} | "
        f"Auto-transcribe: {on_off(auto_transcribe)} | Smart notes: {on_off(auto_smart_notes)}\n\n"
        f"To attach to a calendar event, call create_event with this conference_data "
        f"(do NOT also set add_google_meet):\n"
        f"{json.dumps(conference_data)}"
    )
