"""Event-driven post-match player interview feature (question generation + voice reply listener)."""

from commentary_bot.features.player_interview.context import (
    MatchInterviewDossier,
    MatchPlayerContext,
    ResponderAssignment,
    build_snapshot_match_dossier,
    format_interview_question_html,
    is_forfeit_match,
    load_interview_config,
    select_interview_responders,
)
from commentary_bot.features.player_interview.generator import (
    generate_and_send_match_interviews,
)
from commentary_bot.features.player_interview.listener import InterviewListener
from commentary_bot.features.player_interview.transcriber import (
    InterviewTranscriber,
    TranscriptionResult,
)

__all__ = [
    "InterviewListener",
    "InterviewTranscriber",
    "MatchInterviewDossier",
    "MatchPlayerContext",
    "ResponderAssignment",
    "TranscriptionResult",
    "build_snapshot_match_dossier",
    "format_interview_question_html",
    "generate_and_send_match_interviews",
    "is_forfeit_match",
    "load_interview_config",
    "select_interview_responders",
]
