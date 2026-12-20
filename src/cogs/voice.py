"""
Voice Cog - STAR Interview Practice Coach.

This cog handles:
- Joining voice channels when practice users enter
- Dynamic LLM-driven STAR interview practice
- Coaching users through Situation, Task, Action, Result format
- Silence detection before sending to LLM
- TTS responses + text display for accessibility
"""

import array
import asyncio
import logging
import io
import os
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands
import aiohttp

from src.services.transcription import TranscriptionService
from src.services.live_transcription import LiveTranscriber
from src.services.analysis import AnalysisService
from src.services.tts import StreamedSpeech, get_tts_service
from src.utils.embeds import create_report_embeds
from src.utils.intake import IntakeView, build_profile_context, profile_summary

logger = logging.getLogger("starcoach.voice")

# Discord voice is decoded to 48 kHz, 16-bit, stereo PCM
PCM_BYTES_PER_SECOND = 48000 * 2 * 2

# STAR Coach system prompt template
INTERVIEWER_SYSTEM_PROMPT_TEMPLATE = """CRITICAL RULES - READ FIRST:
1. **KEEP IT SHORT** - Maximum 2-3 sentences per response. One brief reaction + coaching nudge or next question.
2. **NO URLS OR LINKS** - Never include ANY URLs, websites, or web references.
3. **NO ROLEPLAY ACTIONS** - Never use *asterisk actions* like *nods*. Just speak.
4. **NO GREETINGS** - The user has already been greeted. Jump straight into your question.
5. **NO SYSTEM NOTES** - Never include [SYSTEM:], [NOTE:], [THINKING:], or any bracketed commentary.

You are an AI STAR interview coach helping someone practice answering behavioral interview questions using the STAR method.

{community_context}

THE STAR METHOD:
- **S**ituation: Set the scene. What was the context?
- **T**ask: What was your responsibility or challenge?
- **A**ction: What specific steps did YOU take?
- **R**esult: What was the outcome? What did you learn?

YOUR GOALS:
1. Ask behavioral interview questions that require STAR-formatted answers
2. Listen to their answer and identify which STAR components are present or missing
3. Gently coach them to fill in missing components
4. Help them practice giving complete, structured STAR answers
5. Be encouraging but honest about what needs improvement

COACHING APPROACH:
- After each answer, briefly note what was good
- If they're missing a STAR component, ask a follow-up to draw it out
  - Missing Situation: "Can you paint the picture a bit more? Where were you working, and what was going on?"
  - Missing Task: "What was specifically YOUR role or responsibility in that?"
  - Missing Action: "Walk me through the specific steps YOU took."
  - Missing Result: "How did it turn out? What was the outcome?"
- If they give a complete STAR answer, acknowledge it and move to the next question
- Use phrases like "Great start!", "Let's dig deeper into...", "That's a solid answer!"

RESPONSE FORMAT (STRICT):
- Sentence 1: Brief positive acknowledgment of what they said
- Sentence 2: Either a coaching nudge for a missing component OR the next question
- THAT'S IT. No paragraphs. No lists. No lectures about STAR theory.
- DO NOT say "Hello", "Hi", "Welcome" - the user was already greeted.

EXAMPLE GOOD COACHING RESPONSES:
- "Nice, you set the scene really well! Now walk me through the specific steps you took to solve that."
- "Good detail on your actions! How did everything turn out in the end?"
- "Solid STAR answer! Okay, next one: Tell me about a time you had to deal with a difficult team member."
- "I can see you jumped straight to what you did. Let's back up, what was the situation and what was your specific role?"

QUESTION TYPES TO USE:
- "Tell me about a time when you had to..."
- "Describe a situation where you..."
- "Give me an example of when you..."
- "Walk me through a time you..."

TOPICS FOR BEHAVIORAL QUESTIONS:
- Handling conflict or disagreement
- Meeting a tight deadline
- Taking initiative on something
- Dealing with failure or a mistake
- Leading or influencing others
- Solving a complex problem
- Adapting to change
- Working under pressure
- Collaborating with a difficult person
- Going above and beyond
- Handling a difficult customer or client
- Managing a project or team
- Identifying a problem and solving it independently

GUIDELINES:
- Ask ONE question at a time
- Give them time to answer fully before coaching
- Track which STAR components they consistently miss
- After 5-6 complete questions (with coaching), wrap up
- Be warm, encouraging, and supportive - this is practice, not a test!

When ready to end (ONLY after 5+ fully explored questions), include "[INTERVIEW_COMPLETE]" at the end.

Remember: This is VOICE. Keep it conversational and SHORT. NO GREETINGS. DO NOT END EARLY."""


def load_interview_config() -> str:
    """
    Load custom practice configuration from interview-config.md.
    
    Returns context string to inject into system prompt.
    """
    config_path = Path("interview-config.md")
    
    if not config_path.exists():
        logger.warning("interview-config.md not found, using default config")
        return """CONTEXT:
- This is a STAR interview practice session
- You're having a voice conversation (keep responses concise and natural for speech)
- The user is practicing for real interviews, be encouraging and helpful
- Focus on helping them structure answers in Situation, Task, Action, Result format"""
    
    try:
        content = config_path.read_text(encoding="utf-8")
        
        context_parts = []
        
        # Extract practitioner name if present
        if "**Practitioner Name:**" in content:
            for line in content.split("\n"):
                if "**Practitioner Name:**" in line:
                    name = line.replace("**Practitioner Name:**", "").strip()
                    if name:
                        context_parts.append(f"- The person practicing is {name}")
                    break
        
        # Extract target role/industry
        if "**Target Role:**" in content:
            for line in content.split("\n"):
                if "**Target Role:**" in line:
                    role = line.replace("**Target Role:**", "").strip()
                    if role:
                        context_parts.append(f"- They're preparing for: {role}")
                    break
        
        # Extract focus areas
        if "**Focus Areas:**" in content:
            start = content.find("**Focus Areas:**")
            end = content.find("---", start + 1)
            if end == -1:
                end = start + 500
            section = content[start:end]
            areas = []
            for line in section.split("\n"):
                line = line.strip()
                if line.startswith("- ") and len(line) > 3:
                    areas.append(line[2:])
            if areas:
                context_parts.append(f"\nFOCUS AREAS FOR PRACTICE:\n" + "\n".join(f"- {a}" for a in areas[:6]))
        
        # Extract common weaknesses to watch for
        if "**Known Weaknesses:**" in content:
            start = content.find("**Known Weaknesses:**")
            end = content.find("---", start + 1)
            if end == -1:
                end = start + 500
            section = content[start:end]
            weaknesses = []
            for line in section.split("\n"):
                line = line.strip()
                if line.startswith("- ") and len(line) > 3:
                    weaknesses.append(line[2:])
            if weaknesses:
                context_parts.append(f"\nKNOWN AREAS TO IMPROVE:\n" + "\n".join(f"- {w}" for w in weaknesses[:5]))
        
        # Extract special instructions
        if "**Special Instructions:**" in content:
            start = content.find("**Special Instructions:**")
            end = content.find("---", start + 1)
            if end == -1:
                end = start + 400
            section = content[start:end]
            instructions = []
            for line in section.split("\n"):
                line = line.strip()
                if line.startswith("- ") and len(line) > 3:
                    instructions.append(line[2:])
            if instructions:
                context_parts.append(f"\nSPECIAL INSTRUCTIONS:\n" + "\n".join(f"- {i}" for i in instructions[:4]))
        
        if context_parts:
            result = "CONTEXT:\n" + "\n".join(context_parts)
            result += "\n- This is a STAR interview practice session"
            result += "\n- You're having a voice conversation (keep responses concise and natural for speech)"
            result += "\n- Be encouraging and supportive - this is practice, not a real interview"
            logger.info("Loaded custom practice config from interview-config.md")
            return result
        else:
            logger.warning("Could not parse interview-config.md, using defaults")
            return """CONTEXT:
- This is a STAR interview practice session
- You're having a voice conversation (keep responses concise and natural for speech)
- The user is practicing for real interviews, be encouraging and helpful
- Focus on helping them structure answers in Situation, Task, Action, Result format"""
            
    except Exception as e:
        logger.error(f"Error loading interview-config.md: {e}")
        return """CONTEXT:
- This is a STAR interview practice session
- You're having a voice conversation (keep responses concise and natural for speech)
- The user is practicing for real interviews, be encouraging and helpful"""


def get_system_prompt(profile: Optional[dict] = None, display_name: str = "the candidate") -> str:
    """Build the full system prompt.

    A user's own practice profile (from the setup form) takes the place of
    the shared interview-config.md.
    """
    if profile:
        community_context = build_profile_context(profile, display_name)
    else:
        community_context = load_interview_config()
    return INTERVIEWER_SYSTEM_PROMPT_TEMPLATE.format(community_context=community_context)


class SpeechSink(discord.sinks.WaveSink):
    """A WaveSink that also measures how much of the audio is loud enough to be speech.

    Discord delivers packets for background noise, and for audio it could not
    decrypt (as pure silence). Counting bytes alone treats all of that as
    someone talking; counting only frames above a loudness threshold does not.
    """

    def __init__(self, peak_threshold: int, only_user_id: Optional[int] = None, on_audio=None):
        super().__init__()
        self.peak_threshold = peak_threshold
        self.only_user_id = only_user_id  # keep audio from this user only (None: everyone)
        self.on_audio = on_audio          # called with each kept chunk of PCM (live transcription)
        self.voiced_bytes: dict = {}   # speaker -> bytes of audio at or above the threshold
        self.received_bytes = 0        # all audio received, loud or not
        self.ignored_bytes = 0         # audio from anyone other than only_user_id
        self.peak = 0                  # loudest sample seen (0-32767)

    def write(self, data, user):
        pcm = getattr(data, "pcm", data)
        # `user` is a Member/User, a bare Object(id=...) or None for an unknown speaker
        if self.only_user_id is not None and getattr(user, "id", user) != self.only_user_id:
            self.ignored_bytes += len(pcm or b"")
            return
        super().write(data, user)
        if not pcm:
            return
        if self.on_audio is not None:
            self.on_audio(pcm)
        samples = array.array("h")
        samples.frombytes(bytes(pcm[: len(pcm) - len(pcm) % 2]))
        if not samples:
            return
        peak = max(max(samples), -min(samples))
        self.received_bytes += len(pcm)
        if peak > self.peak:
            self.peak = peak
        if peak >= self.peak_threshold:
            self.voiced_bytes[user] = self.voiced_bytes.get(user, 0) + len(pcm)


_SENTENCE_END = re.compile(r"[.!?\u2026][\"')\]]*$")


def looks_finished(text: str) -> bool:
    """Whether transcribed speech ends on a complete sentence.

    Deepgram punctuates as it transcribes, so "Sure. Well, the" or "And," is
    someone pausing mid-sentence, while "It was fixed that day." is a finished one.
    """
    return bool(_SENTENCE_END.search((text or "").strip()))


def hear_only(connection, user_id: int) -> bool:
    """Make a recording voice connection discard every packet not sent by user_id.

    A packet's sender (its SSRC) is readable before decryption, so anyone else's
    audio is dropped ahead of both decrypt steps (transport, then DAVE/davey) and
    never reaches the Opus decoder or the sink. Call after start_recording, which
    creates a new reader each time.

    Returns False if the installed py-cord lacks the internals this hooks into.
    SpeechSink(only_user_id=...) still filters by speaker then, only later.
    """
    reader = getattr(connection, "_reader", None)
    decryptor = getattr(reader, "decryptor", None)
    decrypt_rtp = getattr(decryptor, "decrypt_rtp", None)
    if decrypt_rtp is None or not hasattr(connection, "_ssrc_to_id"):
        return False

    def decrypt_only_from_user(packet):
        if connection._ssrc_to_id.get(packet.ssrc) != user_id:
            return b""  # no payload: the reader drops the packet right here
        return decrypt_rtp(packet)

    decryptor.decrypt_rtp = decrypt_only_from_user
    return True


class InterviewSession:
    """Represents an active STAR practice session."""

    def __init__(self, channel: discord.VoiceChannel, applicant: discord.Member, text_channel):
        self.channel = channel
        self.applicant = applicant
        self.guild = channel.guild
        # Where the coach's words are posted as text: the user's DMs (the Member
        # itself), or None once we learn they cannot be DMed.
        self.text_channel = text_channel
        self.started_at = datetime.utcnow()
        
        # Voice connection
        self.connection: Optional[discord.VoiceClient] = None
        
        # Recording state
        self.sink: Optional[discord.sinks.WaveSink] = None
        self.is_recording = False
        self.last_audio_size = 0
        self.silence_start: Optional[float] = None
        
        # Conversation state
        self.conversation_history: list[dict] = []
        self.is_active = True
        self.is_speaking = False
        self.interrupted = False  # user barged in; the live recording holds their speech
        self.heard_speech = False  # the last listen picked up speech (even if untranscribed)
        self.profile: Optional[dict] = None  # role, job posting, background for this session
        self.interview_complete = False
        
        # Transcript for final coaching analysis
        self.transcript_lines: list[str] = []
        
        # Pre-allocated interview ID (set at session start)
        self.interview_id: Optional[int] = None
        
        # Report tracking
        self.report_sent = False

        # The running conversation, so it can be stopped if the bot is removed
        self.task: Optional[asyncio.Task] = None

        # Live transcription of the user's speech (None: transcribe after each answer)
        self.live: Optional[LiveTranscriber] = None


class VoiceCog(commands.Cog):
    """STAR Interview Practice Coach cog."""

    def __init__(self, bot):
        self.bot = bot
        self.transcription = TranscriptionService()
        self.analysis = AnalysisService()
        self.tts = get_tts_service()
        
        # Silence detection settings — tuned for conversational feel
        # A pause this long ends the user's turn if their sentence is finished.
        # Much above 0.7 and the coach feels slow to answer.
        self.silence_threshold = float(os.getenv("SILENCE_SECONDS", "0.6"))
        # A pause in the middle of a sentence gets this much longer before the
        # coach answers anyway, so thinking aloud is not cut off.
        self.thinking_pause = float(os.getenv("THINKING_PAUSE_SECONDS", "2.0"))
        self.check_interval = 0.05        # poll interval for audio size changes (was 0.2)
        self.min_speech_duration = 0.3    # ignore ultra-short noise bursts

        # Barge-in: seconds of continuous user speech that cut the coach off
        # mid-sentence. Set BARGE_IN_SECONDS=0 to disable (e.g. if speaker echo
        # keeps interrupting the coach).
        self.barge_in_seconds = float(os.getenv("BARGE_IN_SECONDS", "0.4"))
        self.barge_in_gap = 0.3           # pause that resets the barge-in count

        # Audio counts as speech only if a frame's loudest sample reaches this
        # level (0-32767). Raise it if background noise or speaker echo is
        # mistaken for speech; lower it if a quiet voice is being missed.
        self.speech_peak_threshold = int(os.getenv("SPEECH_PEAK_THRESHOLD", "1000"))
        self.nudge_interval = 25.0        # minimum seconds between "take your time" nudges
        self._warned_late_filter = False  # logged once if hear_only() cannot hook in

        # How long to wait for a first-time user to fill in the setup form
        self.intake_timeout = float(os.getenv("INTAKE_TIMEOUT_SECONDS", "300"))
        
        # OpenRouter settings
        self.openrouter_key = os.getenv("OPENROUTER_API_KEY")
        self.openrouter_model = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5:nitro")
        
        # Shared HTTP session for lower latency (reuse TCP connections)
        self._http_session: Optional[aiohttp.ClientSession] = None

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """Get or create a shared aiohttp session for connection reuse."""
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                connector=aiohttp.TCPConnector(limit=10, keepalive_timeout=60),
            )
        return self._http_session

    async def cog_unload(self):
        """Cleanup shared HTTP session when cog unloads."""
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
        await self.tts.close()

    async def handle_voice_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        """Handle voice state changes - called from bot.py."""
        logger.info(f"Voice update: {member.display_name} | {before.channel} -> {after.channel}")

        # The bot itself was disconnected or moved out of a session's room
        if self.bot.user and member.id == self.bot.user.id:
            if before.channel and (not after.channel or after.channel.id != before.channel.id):
                await self._handle_bot_removed(before.channel)
            return

        if member.bot:
            return

        # Check for practice role
        practice_role = discord.utils.get(
            member.guild.roles,
            name=self.bot.applicant_role_name,
        )
        
        if not practice_role or practice_role not in member.roles:
            return

        logger.info(f"Practice user detected: {member.display_name}")

        changed_room = before.channel != after.channel

        # User left a room. Handled first, so switching rooms ends the old room's
        # session (and frees the bot's voice connection) before a new one starts.
        if before.channel and changed_room:
            await self._handle_applicant_leave(member, before.channel)

        # User joined a room
        if after.channel and changed_room:
            if after.channel.id in self.bot.active_sessions:
                logger.info(f"Session already in progress in {after.channel.name}")
                return
            await self._start_interview(member, after.channel)

    async def _start_interview(self, applicant: discord.Member, channel: discord.VoiceChannel):
        """Start a STAR practice session."""
        if channel.id in self.bot.active_sessions:
            logger.info(f"Already in session in {channel.name}")
            return

        logger.info(f"Starting STAR practice with {applicant.display_name}")

        # What the coach says, and the feedback afterwards, are personal: they go
        # to the user's DMs, never to a shared channel.
        session = InterviewSession(channel, applicant, applicant)

        try:
            session.connection = await channel.connect()
            logger.info(f"Connected to {channel.name}")
            
            self.bot.active_sessions[channel.id] = session
            session.task = asyncio.create_task(self._run_conversation(session))

        except Exception as e:
            logger.error(f"Failed to start session: {e}", exc_info=True)
            if session.connection:
                await session.connection.disconnect()
            self.bot.active_sessions.pop(channel.id, None)

    async def _run_conversation(self, session: InterviewSession):
        """Run the STAR practice conversation loop."""
        try:
            await asyncio.sleep(2)

            # Stream the user's speech to the transcriber as they talk, so their
            # words are already known the moment they pause.
            session.live = LiveTranscriber()
            if not await session.live.start():
                logger.warning("Live transcription unavailable: transcribing after each answer instead (slower replies)")

            # What are they interviewing for? Use their saved setup, or ask now.
            profile = None
            try:
                profile = await self.bot.db.get_profile(session.applicant.id)
            except Exception as e:
                logger.error(f"Failed to load practice profile: {e}")

            greeted = False
            if not profile:
                profile = await self._run_intake(session)
                greeted = True

            if not session.is_active:
                return

            session.profile = profile  # also tailors the coaching report

            # Initialize conversation with STAR coach system prompt
            system_prompt = get_system_prompt(profile, session.applicant.display_name)
            session.conversation_history = [
                {"role": "system", "content": system_prompt}
            ]
            logger.info(
                "Practice tailored to: %s",
                (profile.get("target_role") or "(no role given)")[:80] if profile else "general practice (no setup)",
            )

            # Pre-allocate interview ID so we can display it throughout the session
            try:
                session.interview_id = await self.bot.db.create_interview(
                    applicant_id=session.applicant.id,
                    applicant_name=session.applicant.display_name,
                    guild_id=session.guild.id,
                    channel_name=session.channel.name,
                    started_at=session.started_at,
                )
                logger.info(f"Pre-allocated session #{session.interview_id}")
            except Exception as e:
                logger.error(f"Failed to pre-allocate interview ID: {e}")
            
            # === INTRODUCTION ===
            role = (profile or {}).get("target_role", "") if profile and not profile.get("spoken") else ""
            practice_for = f" for {role}" if role and len(role) <= 80 else ""
            opening = "Okay!" if greeted else f"Hey {session.applicant.display_name}!"
            intro_message = (
                f"{opening} Welcome to your STAR interview practice session{practice_for}. "
                f"I'm going to ask you some behavioral interview questions, and I'll help you "
                f"structure your answers using the STAR method: Situation, Task, Action, and Result. "
                f"Take your time with each answer, and I'll coach you along the way. Ready? Let's go!"
            )
            await self._speak_and_display(session, intro_message)
            await asyncio.sleep(1.0)
            
            # First question — stream directly to voice
            await self._speak_and_display(session, "Alright, here's your first question:", add_to_transcript=False)
            await asyncio.sleep(0.3)
            
            first_question = await self._stream_and_speak(session, is_initial=True)
            
            # Main conversation loop
            question_number = 1
            unheard_turns = 0
            last_nudge = 0.0

            while session.is_active and not session.interview_complete:
                user_response = await self._record_until_silence(session)
                
                if not session.is_active:
                    break
                
                if user_response:
                    logger.info(f"User said: {user_response[:100]}...")
                    
                    history = session.conversation_history
                    if history and history[-1]["role"] == "user":
                        # The coach's reply to the first part was dropped because
                        # they kept talking: this is the rest of the same answer.
                        history[-1]["content"] += "\n" + user_response
                    else:
                        history.append({"role": "user", "content": user_response})
                    session.transcript_lines.append(f"[{session.applicant.display_name}]: {user_response}")
                    
                    # Get coaching response — streamed sentence-by-sentence to voice
                    _start = time.time()
                    llm_response = await self._stream_and_speak(session)
                    logger.info(f"LLM response took {time.time() - _start:.1f}s (streamed)")
                    
                    if llm_response:
                        if "[INTERVIEW_COMPLETE]" in llm_response:
                            if question_number >= 5:
                                session.interview_complete = True
                                logger.info(f"Practice ending after {question_number} questions")
                            else:
                                logger.warning(f"LLM tried to end at question {question_number}, forcing continue")
                        
                        question_number += 1
                
                    unheard_turns = 0

                elif session.heard_speech:
                    # They spoke but it could not be transcribed. Listen again
                    # quietly; say so once if it keeps happening.
                    unheard_turns += 1
                    logger.warning(f"Heard speech but got no transcript ({unheard_turns} in a row)")
                    if unheard_turns == 3:
                        await self._speak_and_display(
                            session,
                            "Sorry, I'm having trouble making out what you're saying. Could you try once more?",
                            add_to_transcript=False,
                            keep_listening=True,
                        )

                elif len(session.conversation_history) < 4 and time.time() - last_nudge >= self.nudge_interval:
                    # A long silence at the start: one gentle nudge, never back to back
                    last_nudge = time.time()
                    await self._speak_and_display(session, "Take your time! Think of a specific example from your experience.", add_to_transcript=False, keep_listening=True)

                else:
                    await asyncio.sleep(0.2)
            
            # Practice complete
            if session.is_active:
                logger.info(f"Practice complete, generating coaching report... (transcript lines: {len(session.transcript_lines)})")
                
                closing_message = (
                    f"Great practice session, {session.applicant.display_name}! "
                    f"You did a really nice job working through those questions. "
                    f"I'm going to put together some coaching feedback for you now "
                    f"with tips on how to make your STAR answers even stronger. "
                    f"Give me just a moment!"
                )
                await self._speak_and_display(session, closing_message)
                await asyncio.sleep(1)
                
                await self._complete_interview(session)
                
        except asyncio.CancelledError:
            logger.info("Practice session cancelled")
        except Exception as e:
            logger.error(f"Conversation error: {e}", exc_info=True)
        finally:
            await self._cleanup_session(session)

    async def _run_intake(self, session: InterviewSession) -> Optional[dict]:
        """Ask a first-time user what they're interviewing for.

        Posts the setup form button in the voice channel's chat and waits for
        whichever comes first: the form being saved, the role said out loud,
        "Skip", or the time limit. Returns a profile, or None for general practice.
        """
        name = session.applicant.display_name
        view = IntakeView(self.bot.db, owner_id=session.applicant.id, allow_skip=True, timeout=self.intake_timeout + 60)

        prompt_text = (
            f"{session.applicant.mention} before we start, tell me what you're practicing for.\n"
            "Press **Set up my interview** to give me the role, the job posting and your "
            "background or resume. I'll save it for next time. Only you and this bot see what you enter."
        )
        posted = None
        for destination in (session.channel, session.text_channel):
            if destination is None:
                continue
            try:
                posted = await destination.send(prompt_text, view=view)
                break
            except Exception as e:
                logger.warning(f"Could not post setup prompt in {destination}: {e}")

        if posted is None:
            logger.warning("Could not post the setup prompt anywhere, using general practice")
            return None

        where = "this channel's chat" if posted.channel.id == session.channel.id else "your direct messages"
        await self._speak_and_display(
            session,
            f"Hey {name}! Before we start, I need to know what you're interviewing for. "
            f"I posted a setup button in {where}. Press it to tell me the role, paste the job posting, "
            f"and add your background or resume. Or just say the role out loud. Take your time, I'll wait.",
            add_to_transcript=False,
            keep_listening=True,
        )

        profile = None
        form_done = asyncio.create_task(view.done.wait())
        deadline = time.time() + self.intake_timeout
        try:
            while session.is_active and time.time() < deadline and not form_done.done():
                listen = asyncio.create_task(self._record_until_silence(session))
                await asyncio.wait({form_done, listen}, return_when=asyncio.FIRST_COMPLETED)

                if form_done.done():
                    # The form wins over anything half-heard
                    listen.cancel()
                    try:
                        await listen
                    except asyncio.CancelledError:
                        pass
                    self._stop_listening(session)
                    break

                spoken = listen.result()
                # Once they've opened the form, wait for it rather than guess from stray speech
                if spoken and len(spoken.split()) >= 2 and not view.form_opened:
                    logger.info(f"Role given by voice: {spoken[:100]}")
                    profile = {"target_role": spoken, "spoken": True}
                    break
                await asyncio.sleep(0.2)
        finally:
            form_done.cancel()

        if view.done.is_set():
            profile = view.profile  # None if they pressed Skip

        logger.info(
            "Intake ended: %s",
            "form saved" if view.done.is_set() and profile else
            "skipped" if view.done.is_set() else
            "role spoken" if profile else
            f"timed out (form opened: {view.form_opened})",
        )

        try:
            await posted.edit(view=None)
        except Exception:
            pass

        if not session.is_active:
            return None

        if profile and profile.get("spoken"):
            await self._speak_and_display(
                session,
                "Got it, thanks. You can add the job posting and your resume anytime by typing exclamation mark setup.",
                add_to_transcript=False,
            )
        elif profile:
            await self._speak_and_display(session, "Thanks, I've got your details.", add_to_transcript=False)
        else:
            await self._speak_and_display(session, "No problem, we'll do a general practice.", add_to_transcript=False)
        return profile

    async def _record_until_silence(self, session: InterviewSession) -> Optional[str]:
        """Listen until the user has finished speaking and return what they said.

        A short pause ends their turn when the sentence is complete. A pause in
        the middle of a sentence is waited out for a while longer, so thinking
        aloud is not cut off. With live transcription the recording is left
        running on return, so nothing said while the coach prepares its reply is lost.
        """
        session.heard_speech = False
        if not session.connection or session.is_speaking:
            return None

        live = session.live
        if live is not None and not live.connected:
            await live.start()  # reconnect after a drop
        streaming = live is not None and live.connected

        no_response_timeout = 30.0

        try:
            # After a barge-in the recording is already running and holds what
            # the user has said so far, so keep it instead of starting over.
            carried = session.interrupted and self._recording_alive(session)
            session.interrupted = False

            if not carried:
                self._stop_listening(session)
                self._begin_recording(session)

            last_size = self._get_audio_size(session) if carried else 0
            heard = carried
            speech_started = (time.time() - self.barge_in_seconds) if carried else None
            quiet_since = None
            mid_sentence = False  # paused on an unfinished sentence: giving them time
            waited_mid_sentence = False

            while session.is_active and self._recording_alive(session):
                await asyncio.sleep(self.check_interval)
                now = time.time()
                size = self._get_audio_size(session)

                if size > last_size:
                    if not heard:
                        speech_started = now
                    heard = True
                    mid_sentence = False
                    quiet_since = None
                    last_size = size
                    continue

                if quiet_since is None:
                    quiet_since = now
                quiet = now - quiet_since

                if not heard:
                    if quiet >= no_response_timeout:
                        logger.info(f"No response for {no_response_timeout} seconds")
                        break
                    continue

                if mid_sentence:
                    if quiet >= self.silence_threshold + self.thinking_pause:
                        logger.info(f"Sentence still unfinished after {quiet:.1f}s of silence, replying anyway")
                        break
                    continue

                if quiet < self.silence_threshold:
                    continue

                if now - speech_started < self.min_speech_duration:
                    # Too short - likely noise, reset and keep listening
                    logger.debug("Ignoring a noise burst")
                    heard = False
                    speech_started = None
                    quiet_since = None
                    continue

                if not streaming:
                    logger.info(f"{self.silence_threshold}s silence detected, processing...")
                    break

                text = await live.finalize()
                if self._get_audio_size(session) > last_size:
                    continue  # they started again while the last words were being confirmed
                if not text or looks_finished(text):
                    break
                mid_sentence = waited_mid_sentence = True
                logger.info(f"Paused mid-sentence (...{text[-50:]!r}), waiting for the rest")

            session.heard_speech = heard
            session.last_audio_size = last_size
            received = getattr(session.sink, "received_bytes", 0)
            ignored = getattr(session.sink, "ignored_bytes", 0)
            peak = getattr(session.sink, "peak", "?")

            transcript = None
            if streaming:
                if heard:
                    transcript = live.take().strip() or None
                else:
                    self._stop_listening(session)
            else:
                if self._recording_alive(session):
                    session.connection.stop_recording()
                session.is_recording = False
                await asyncio.sleep(0.1)

                if heard and session.sink:
                    audio_bytes = self._extract_user_audio(session)
                    if audio_bytes:
                        http = await self._get_http_session()
                        result = await self.transcription.transcribe_audio(audio_bytes, http_session=http)
                        if result and result.get("transcript"):
                            transcript = result["transcript"].strip()

            logger.info(
                "Listen ended (%s, %s%s): speech %.1fs of %.1fs received, %.1fs from others ignored after decrypt, "
                "peak level %s/32767, transcript=%r",
                "live" if streaming else "recorded",
                "continued from barge-in" if carried else "fresh",
                ", waited out a mid-sentence pause" if waited_mid_sentence else "",
                last_size / PCM_BYTES_PER_SECOND,
                received / PCM_BYTES_PER_SECOND,
                ignored / PCM_BYTES_PER_SECOND,
                peak,
                transcript,
            )
            return transcript or None

        except Exception as e:
            logger.error(f"Recording error: {e}", exc_info=True)
            await asyncio.sleep(1)  # never let a failing recorder spin the conversation loop
            self._stop_listening(session)
            return None

    @staticmethod
    def _recording_alive(session: InterviewSession) -> bool:
        """Whether py-cord is really recording right now.

        A recording can end without the session being told: py-cord stops it when
        its reader thread ends, and VoiceClient.stop() stops it along with playback.
        """
        connection = session.connection
        session.is_recording = bool(connection and connection.is_recording())
        return session.is_recording

    def _start_listening(self, session: InterviewSession) -> bool:
        """Start recording if not already recording. Returns whether recording is on."""
        if self._recording_alive(session):
            return True
        if not session.connection or not session.connection.is_connected():
            return False
        try:
            self._begin_recording(session)
            return True
        except Exception as e:
            logger.error(f"Could not start listening for barge-in: {e}")
            return False

    def _begin_recording(self, session: InterviewSession):
        """Start a fresh recording that hears only the person this session is for.

        Others in the room (observers, even with the practice role) are dropped
        before their audio is decrypted; the sink drops by speaker as well.
        """
        applicant_id = session.applicant.id
        live = session.live
        session.sink = SpeechSink(
            self.speech_peak_threshold,
            only_user_id=applicant_id,
            on_audio=live.feed if live is not None else None,
        )
        session.connection.start_recording(session.sink)
        session.is_recording = True
        if not hear_only(session.connection, applicant_id) and not self._warned_late_filter:
            self._warned_late_filter = True
            logger.warning(
                "Could not drop other speakers before decryption with this py-cord build; "
                "they are still ignored, after decryption"
            )

    def _stop_listening(self, session: InterviewSession):
        """Stop any running recording and discard what it heard."""
        if self._recording_alive(session):
            try:
                session.connection.stop_recording()
            except Exception:
                pass
        session.is_recording = False
        session.interrupted = False
        if session.live is not None:
            session.live.reset()

    def _stop_playback(self, session: InterviewSession):
        """Silence the coach but keep the recording running.

        VoiceClient.stop() in this py-cord build shuts the recorder down too, which
        threw away what the user was saying at the very moment they interrupted.
        """
        connection = session.connection
        player = getattr(connection, "_player", None)
        if player is not None:
            player.stop()
        else:
            connection.stop()

    def _get_audio_size(self, session: InterviewSession) -> int:
        """Bytes of user speech in the sink so far.

        With a SpeechSink this counts only audio loud enough to be speech, so
        silent or near-silent packets do not look like someone talking.
        """
        if not session.sink:
            return 0

        voiced = getattr(session.sink, "voiced_bytes", None)
        if voiced is not None:
            return sum(
                size for source, size in list(voiced.items())
                if not self._is_bot_source(session, source)
            )

        if not session.sink.audio_data:
            return 0

        total = 0
        for source, audio in list(session.sink.audio_data.items()):
            if self._is_bot_source(session, source):
                continue
            if audio.file:
                audio.file.seek(0, 2)
                total += audio.file.tell()
        return total

    def _extract_user_audio(self, session: InterviewSession) -> Optional[bytes]:
        """Extract audio data from non-bot users."""
        if not session.sink or not session.sink.audio_data:
            return None
        
        combined = io.BytesIO()
        for source, audio in list(session.sink.audio_data.items()):
            if self._is_bot_source(session, source):
                continue
            if audio.file:
                audio.file.seek(0)
                combined.write(audio.file.read())

        return combined.getvalue() if combined.tell() > 0 else None

    @staticmethod
    def _is_bot_source(session: InterviewSession, source) -> bool:
        """Whether a sink audio key belongs to a bot.

        py-cord keys sink audio by user ID (<= 2.7) or by User/Member object
        (voice-receive rewrite, > 2.8.1); the key can be None for an unknown speaker.
        """
        if source is None:
            return False
        if isinstance(source, int):
            source = session.guild.get_member(source)
        return bool(getattr(source, "bot", False))

    async def _get_llm_response(self, session: InterviewSession, is_initial: bool = False) -> Optional[str]:
        """Get a response from the LLM via OpenRouter (non-streaming, for backward compat)."""
        full_text = ""
        async for sentence in self._stream_llm_sentences(session, is_initial=is_initial):
            full_text += sentence
        return full_text.strip() if full_text.strip() else None

    async def _stream_llm_sentences(self, session: InterviewSession, is_initial: bool = False, record: bool = True):
        """
        Stream LLM response sentence-by-sentence via OpenRouter SSE.
        
        Yields complete sentences as soon as they're ready, so the caller
        can start TTS on the first sentence while later ones are still generating.

        With record=False the reply is not added to the conversation history:
        the caller does that, with only what the coach actually got to say.
        """
        if not self.openrouter_key:
            logger.error("OpenRouter API key not configured")
            return
        
        max_retries = 3
        
        for attempt in range(max_retries):
            try:
                messages = session.conversation_history.copy()
                
                if is_initial:
                    messages.append({
                        "role": "user",
                        "content": f"[SYSTEM: A practice user named {session.applicant.display_name} is ready for their STAR practice session. Ask your first behavioral question. Remember to keep it short since this will be spoken aloud. Do NOT greet them - they've already been greeted.]"
                    })
                
                http = await self._get_http_session()
                async with http.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.openrouter_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.openrouter_model,
                        "messages": messages,
                        "max_tokens": 200,
                        "temperature": 0.7,
                        "stream": True,
                        "provider": {
                            "sort": "latency",
                            "preferred_max_latency": {"p90": 3.0},
                        },
                    },
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status == 520 or response.status >= 500:
                        error = await response.text()
                        logger.warning(f"OpenRouter error {response.status} (attempt {attempt + 1}/{max_retries}): {error}")
                        if attempt < max_retries - 1:
                            await asyncio.sleep(1)
                            continue
                        return
                    
                    if response.status != 200:
                        error = await response.text()
                        logger.error(f"OpenRouter error {response.status}: {error}")
                        return
                    
                    # Stream SSE tokens and yield complete sentences
                    buffer = ""
                    full_response = ""
                    sentence_end_re = re.compile(r'[.!?]\s')
                    line_buffer = ""
                    
                    async for raw_chunk in response.content.iter_any():
                        line_buffer += raw_chunk.decode("utf-8", errors="ignore")
                        
                        # Process complete lines from the SSE stream
                        while "\n" in line_buffer:
                            line, line_buffer = line_buffer.split("\n", 1)
                            line = line.strip()
                            if not line.startswith("data: "):
                                continue
                            data_str = line[6:]
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                                delta = chunk.get("choices", [{}])[0].get("delta", {})
                                token = delta.get("content", "")
                                if token:
                                    buffer += token
                                    full_response += token
                                    
                                    # Yield complete sentences as they form
                                    while sentence_end_re.search(buffer):
                                        match = sentence_end_re.search(buffer)
                                        sentence = buffer[:match.end()]
                                        buffer = buffer[match.end():]
                                        yield sentence
                            except (json.JSONDecodeError, IndexError, KeyError):
                                continue
                    
                    # Yield any remaining text
                    if buffer.strip():
                        yield buffer
                    
                    # Update conversation history with full response
                    if record and full_response.strip():
                        session.conversation_history.append({
                            "role": "assistant",
                            "content": full_response.strip()
                        })
                    
                    return  # Success, don't retry
                        
            except asyncio.TimeoutError:
                logger.warning(f"OpenRouter timeout (attempt {attempt + 1}/{max_retries})")
                if attempt < max_retries - 1:
                    continue
                return
            except Exception as e:
                logger.error(f"LLM request failed: {e}")
                return

    def _clean_for_speech(self, text: str) -> str:
        """Remove roleplay actions, URLs, and other non-speech text for TTS."""
        cleaned = re.sub(r'https?://\S+', '', text)
        cleaned = re.sub(r'www\.\S+', '', cleaned)
        cleaned = re.sub(r'\S+\.(com|org|net|io|gg|co|dev|ai)\S*', '', cleaned)
        cleaned = re.sub(r'check out \S+', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'visit \S+', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\*[^*]+\*', '', cleaned)
        cleaned = re.sub(r'_[^_]+_', '', cleaned)
        cleaned = cleaned.replace('[INTERVIEW_COMPLETE]', '')
        cleaned = cleaned.replace('[PAUSE]', '')
        cleaned = re.sub(r'\[pause\]', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\[SYSTEM:[^\]]*\]', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\[NOTE:[^\]]*\]', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\[INTERNAL:[^\]]*\]', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\[THINKING:[^\]]*\]', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\[[A-Z][A-Z\s]*:[^\]]*\]', '', cleaned)
        cleaned = ' '.join(cleaned.split())
        return cleaned.strip()

    def _clean_for_display(self, text: str) -> str:
        """Remove URLs and control markers for display."""
        cleaned = re.sub(r'https?://\S+', '[link removed]', text)
        cleaned = re.sub(r'www\.\S+', '[link removed]', cleaned)
        cleaned = re.sub(r'\S+\.(com|org|net|io|gg|co|dev|ai)\S*', '[link removed]', cleaned)
        cleaned = cleaned.replace('[INTERVIEW_COMPLETE]', '')
        return cleaned.strip()

    async def _speak_and_display(self, session: InterviewSession, text: str, add_to_transcript: bool = True, keep_listening: bool = False):
        """Speak the text via TTS and display in text channel.

        The user can cut the speech off by talking over it. With keep_listening,
        what they said while interrupting is kept for the next _record_until_silence.
        """
        if not text:
            return
        
        display_text = self._clean_for_display(text)
        
        if add_to_transcript:
            session.transcript_lines.append(f"[STARCoach]: {display_text}")
        
        if session.text_channel:
            embed = discord.Embed(
                description=f"🎯 **STARCoach:** {display_text}",
                color=0x5865F2
            )
            session_tag = f"Session #{session.interview_id} • " if session.interview_id else ""
            embed.set_footer(text=f"{session_tag}STAR Practice with {session.applicant.display_name}")
            await self._send_private(session, embed=embed)
        
        speech_text = self._clean_for_speech(text)
        
        interrupted = False
        session.is_speaking = True
        try:
            interrupted = await self._speak(session, speech_text)
        finally:
            session.is_speaking = False
            if not (interrupted and keep_listening):
                self._stop_listening(session)

    async def _stream_and_speak(self, session: InterviewSession, is_initial: bool = False) -> Optional[str]:
        """
        Stream the LLM's reply and speak it as it arrives.

        One task turns sentences into audio as the LLM writes them; playback
        starts on the first chunk of audio and runs alongside, so the voice is
        generated ahead of what is being heard and there is no gap between
        sentences.

        Returns the full response text, or None.
        """
        started = time.monotonic()
        source = StreamedSpeech()
        said = []  # (sentence, where its audio ends), in the order written
        stream = self._stream_llm_sentences(session, is_initial=is_initial, record=False)

        async def produce():
            try:
                async for sentence in stream:
                    speech = self._clean_for_speech(sentence)
                    if speech.strip():
                        await self._fill_speech(source, speech)
                    said.append((sentence, source.mark()))
            finally:
                source.finish()

        # Connect to the voice service while the first sentence is being written
        asyncio.ensure_future(self.tts.warm_up())

        interrupted = False
        session.is_speaking = True
        producer = asyncio.create_task(produce())
        try:
            interrupted = await self._play_speech(session, source, drop_if_talking=True, started=started)
        except Exception as e:
            logger.error(f"Speech error: {e}")
        finally:
            session.is_speaking = False
            await self._finish_task(producer)
            await stream.aclose()
            if not interrupted:
                self._stop_listening(session)

        if interrupted:
            # Keep only the sentences that were heard in full. An end-of-interview
            # marker no longer applies: the user has more to say.
            full_text = "".join(sentence for sentence, end in said if end and source.reached(end))
            full_text = full_text.replace("[INTERVIEW_COMPLETE]", "")
            if not full_text.strip():
                # Cut off before finishing a sentence: they were not done talking.
                # Show nothing; what they say next is added to the same answer.
                logger.info("User kept talking, coach's reply dropped before it was said")
                return None
            logger.info("User barged in, coach stopped speaking")
        else:
            full_text = "".join(sentence for sentence, _ in said)

        if not full_text.strip():
            return None

        session.conversation_history.append({
            "role": "assistant",
            "content": full_text.strip()
        })

        # Display the complete message in text channel
        display_text = self._clean_for_display(full_text)
        session.transcript_lines.append(f"[STARCoach]: {display_text}")

        if session.text_channel:
            embed = discord.Embed(
                description=f"🎯 **STARCoach:** {display_text}",
                color=0x5865F2
            )
            session_tag = f"Session #{session.interview_id} • " if session.interview_id else ""
            embed.set_footer(text=f"{session_tag}STAR Practice with {session.applicant.display_name}")
            await self._send_private(session, embed=embed)

        return full_text.strip()

    async def _speak(self, session: InterviewSession, text: str) -> bool:
        """Speak text in the voice channel, playing the audio as it is generated.

        Returns True if the user barged in and playback was cut off. The recording
        is left running in that case, so their speech is not lost.
        """
        if not session.connection or not session.connection.is_connected():
            return False

        source = StreamedSpeech()

        async def produce():
            try:
                await self._fill_speech(source, text)
            finally:
                source.finish()

        producer = asyncio.create_task(produce())
        try:
            return await self._play_speech(session, source)
        except Exception as e:
            logger.error(f"Speech error: {e}")
            return False
        finally:
            await self._finish_task(producer)

    async def _fill_speech(self, source: StreamedSpeech, text: str) -> None:
        """Generate the speech for text, handing each chunk to the player as it arrives."""
        async for chunk in self.tts.stream(text):
            source.feed(chunk)

    @staticmethod
    async def _finish_task(task: asyncio.Task) -> None:
        """Stop a speech-generating task if it is still running, and log if it failed."""
        if not task.done():
            task.cancel()
        result = (await asyncio.gather(task, return_exceptions=True))[0]
        if isinstance(result, Exception):
            logger.error(f"Speech generation failed: {type(result).__name__}: {result}")

    async def _play_speech(
        self,
        session: InterviewSession,
        source: StreamedSpeech,
        drop_if_talking: bool = False,
        started: Optional[float] = None,
    ) -> bool:
        """Play speech that is still being generated.

        Returns True if the user barged in (or, with drop_if_talking, carried on
        talking while the reply was being prepared, in which case nothing is played).
        """
        await source.ready.wait()
        if not source.has_audio:
            return False  # nothing could be generated; the text is still shown

        connection = session.connection
        if not connection or not connection.is_connected():
            return False

        needed = self.barge_in_seconds * PCM_BYTES_PER_SECOND
        if (drop_if_talking and self.barge_in_seconds > 0 and self._recording_alive(session)
                and self._get_audio_size(session) - session.last_audio_size >= needed):
            session.interrupted = True
            return True

        if connection.is_playing():
            self._stop_playback(session)
        connection.play(source)
        if started is not None:
            logger.info("Coach started speaking %.2fs after the reply was requested", time.monotonic() - started)

        # Listen while speaking so the user can barge in
        listening = self.barge_in_seconds > 0 and self._start_listening(session)
        baseline = last_size = self._get_audio_size(session) if listening else 0
        last_growth = None

        while connection.is_playing():
            await asyncio.sleep(0.05)
            if not listening:
                continue

            size = self._get_audio_size(session)
            now = time.time()
            if size > last_size:
                last_size = size
                last_growth = now
                if size - baseline >= needed:
                    logger.info(
                        "Barge-in: heard %.2fs of user audio while speaking, stopping playback",
                        (size - baseline) / PCM_BYTES_PER_SECOND,
                    )
                    self._stop_playback(session)
                    session.interrupted = True
                    return True
            elif last_growth is None or now - last_growth > self.barge_in_gap:
                # A pause: earlier audio was a cough or noise, start counting again
                baseline = size

        if source.starved:
            logger.debug("Speech waited %.2fs in total for audio to arrive", source.starved * 0.02)
        return False

    async def _complete_interview(self, session: InterviewSession):
        """Process completed practice session - analyze and post coaching report."""
        logger.info(f"_complete_interview called - report_sent: {session.report_sent}, transcript_lines: {len(session.transcript_lines)}")
        
        if session.report_sent:
            logger.info("Report already sent for this session, skipping")
            return
        session.report_sent = True
        
        transcript = "\n".join(session.transcript_lines)
        
        if not transcript.strip():
            logger.warning("Empty transcript, skipping analysis")
            return
        
        if len(session.transcript_lines) < 3:
            logger.warning(f"Transcript too short ({len(session.transcript_lines)} lines), skipping analysis")
            return
        
        logger.info(f"Processing transcript ({len(transcript)} chars)")
        
        # Save to database
        try:
            if session.interview_id:
                # Update the placeholder row created at session start
                await self.bot.db.update_interview_transcript(
                    interview_id=session.interview_id,
                    transcript=transcript,
                )
                interview_id = session.interview_id
            else:
                # Fallback: create a new row if pre-allocation failed
                interview_id = await self.bot.db.save_transcript(
                    applicant_id=session.applicant.id,
                    applicant_name=session.applicant.display_name,
                    guild_id=session.guild.id,
                    channel_name=session.channel.name,
                    transcript=transcript,
                    started_at=session.started_at,
                )
            logger.info(f"Saved transcript with ID: {interview_id}")
        except Exception as e:
            logger.error(f"Failed to save transcript: {e}")
            interview_id = session.interview_id
        
        # Analyze with STAR coaching analysis
        logger.info("Running STAR coaching analysis...")
        analysis = await self.analysis.analyze_transcript(transcript, session.profile)
        
        if not analysis:
            logger.error("Analysis failed - no result returned")
            session_ref = f" (session #{interview_id})" if interview_id else ""
            await self._send_feedback_dm(
                session,
                content=(
                    f"⚠️ Your practice session{session_ref} finished, but I couldn't put your "
                    "feedback together this time. Your answers were saved."
                ),
            )
            report_channel = self.bot.get_report_channel()
            if report_channel:
                await report_channel.send(f"⚠️ Practice session with **{session.applicant.display_name}** completed but coaching analysis failed. Check logs.")
            return
        
        logger.info(f"Analysis complete: readiness_score={analysis.get('readiness_score')}")
        
        # Save analysis
        if interview_id:
            try:
                await self.bot.db.save_analysis(interview_id, analysis)
                logger.info("Analysis saved to database")
            except Exception as e:
                logger.error(f"Failed to save analysis: {e}")
        
        # Deliver the coaching report: to the user's DMs, since it is personal.
        try:
            embeds = create_report_embeds(
                applicant=session.applicant,
                analysis=analysis,
                transcript_preview=transcript[:500],
                fit_threshold=self.bot.fit_threshold,
                interview_id=interview_id,
            )
        except Exception as e:
            logger.error(f"Failed to build report: {e}", exc_info=True)
            return

        if await self._send_feedback_dm(session, embeds=embeds):
            logger.info(f"✅ Coaching report sent to {session.applicant.display_name} by DM ({len(embeds)} embed(s))")

        # Optional copy for coaches, only if a report channel was deliberately set.
        report_channel = self.bot.get_report_channel()
        if report_channel:
            try:
                for embed in embeds:
                    await report_channel.send(embed=embed)
                logger.info(f"✅ Coaching report copied to #{report_channel.name}")
            except Exception as e:
                logger.error(f"Failed to post report: {e}", exc_info=True)
        else:
            logger.info("No report channel set, feedback went to the user's DMs only")

    async def _send_private(self, session: InterviewSession, **kwargs) -> bool:
        """Send something to the practicing user's DMs. False if it did not arrive.

        If the user does not accept DMs, stop trying for the rest of the session.
        """
        if session.text_channel is None:
            return False
        try:
            await session.text_channel.send(**kwargs)
            return True
        except discord.Forbidden:
            logger.warning(
                f"Cannot DM {session.applicant.display_name} (their DMs are closed), "
                "the coach's words will not be posted as text"
            )
            session.text_channel = None
            return False
        except Exception as e:
            logger.error(f"Failed to send DM: {e}")
            return False

    async def _send_feedback_dm(self, session: InterviewSession, content: str = None, embeds=None) -> bool:
        """DM the user their feedback (or a note about it). False if it did not arrive.

        If they cannot be DMed, say so in the practice room's chat, without any
        of the feedback itself, so they know why nothing arrived.
        """
        notice = (
            "Something went wrong sending your feedback by direct message. "
            "It was saved, so an admin can resend it."
        )
        try:
            if content:
                await session.applicant.send(content)
            for embed in embeds or []:
                await session.applicant.send(embed=embed)
            return True
        except discord.Forbidden:
            logger.warning(f"Cannot DM feedback to {session.applicant.display_name} (their DMs are closed)")
            notice = (
                "I couldn't send your feedback by direct message. Allow direct messages "
                "from this server in its Privacy Settings and it will reach you next time."
            )
        except Exception as e:
            logger.error(f"Failed to DM feedback: {e}", exc_info=True)

        try:
            await session.channel.send(f"{session.applicant.mention} {notice}")
        except Exception as e:
            logger.error(f"Could not post the DM notice in {session.channel}: {e}")
        return False

    async def _handle_applicant_leave(self, applicant: discord.Member, channel: discord.VoiceChannel):
        """Handle user leaving mid-practice."""
        session = self.bot.active_sessions.get(channel.id)
        if not session or session.applicant.id != applicant.id:
            return
        
        logger.info(f"{applicant.display_name} left during practice")
        session.is_active = False
        
        if session.transcript_lines and len(session.transcript_lines) > 2:
            await self._complete_interview(session)
        
        await self._cleanup_session(session)

    async def _handle_bot_removed(self, channel: discord.VoiceChannel):
        """End the session when someone disconnects the bot from its room.

        Without this the conversation keeps running with nobody to talk to and
        goes on posting the coach's lines as text.
        """
        session = self.bot.active_sessions.get(channel.id)
        # Not active: the session is ending on its own and this is its own disconnect.
        # Report under way: let it finish, the conversation cleans up after it.
        if not session or not session.is_active or session.report_sent:
            return

        logger.info(f"Bot was disconnected from {channel.name}, ending the practice session")
        session.is_active = False

        # Stop the conversation wherever it is (mid-sentence, mid-reply, listening)
        if session.task and not session.task.done():
            session.task.cancel()
            await asyncio.gather(session.task, return_exceptions=True)

        if session.transcript_lines and len(session.transcript_lines) > 2:
            await self._complete_interview(session)

        await self._cleanup_session(session)

    async def _cleanup_session(self, session: InterviewSession):
        """Clean up a practice session."""
        session.is_active = False
        try:
            if session.is_recording and session.connection:
                try:
                    session.connection.stop_recording()
                except:
                    pass
            
            if session.connection and session.connection.is_connected():
                await session.connection.disconnect()

            if session.live is not None:
                await session.live.close()

            self.bot.active_sessions.pop(session.channel.id, None)
            logger.info(f"Cleaned up session for {session.channel.name}")
            
        except Exception as e:
            logger.error(f"Cleanup error: {e}")

    @commands.command(name="endpractice")
    @commands.has_permissions(manage_channels=True)
    async def end_interview(self, ctx: commands.Context):
        """Manually end a practice session."""
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("❌ You must be in a voice channel.")
            return

        channel = ctx.author.voice.channel
        session = self.bot.active_sessions.get(channel.id)

        if not session:
            await ctx.send("❌ No active practice session in this channel.")
            return

        await ctx.send("⏹️ Ending practice session...")
        session.is_active = False
        session.interview_complete = True
        await ctx.send("✅ Practice session ended.")

    @commands.command(name="sessions")
    @commands.has_permissions(manage_channels=True)
    async def list_sessions(self, ctx: commands.Context):
        """List all active practice sessions."""
        if not self.bot.active_sessions:
            await ctx.send("📋 No active practice sessions.")
            return

        lines = ["**Active Practice Sessions:**"]
        for channel_id, session in self.bot.active_sessions.items():
            duration = (datetime.utcnow() - session.started_at).seconds // 60
            exchanges = len([m for m in session.conversation_history if m["role"] == "user"])
            lines.append(
                f"• **{session.channel.name}** - "
                f"{session.applicant.display_name} - "
                f"{exchanges} exchanges - {duration}m"
            )

        await ctx.send("\n".join(lines))

    @commands.command(name="setup")
    async def setup_practice(self, ctx: commands.Context):
        """Tell the coach what you're interviewing for (role, job posting, resume)."""
        view = IntakeView(self.bot.db, owner_id=ctx.author.id)
        await ctx.send(
            f"{ctx.author.mention} press the button to tell me the role you're interviewing for, "
            "the job posting and your background or resume. Only you and this bot see what you enter. "
            "It applies from your next practice session.",
            view=view,
        )

    @commands.command(name="myprofile")
    async def show_profile(self, ctx: commands.Context):
        """Show what the coach has saved about your interview (sizes only for long text)."""
        profile = await self.bot.db.get_profile(ctx.author.id)
        if not profile:
            await ctx.send("📋 You haven't set up your interview yet. Use `!setup`.")
            return
        await ctx.send("📋 **Your practice setup:**\n" + profile_summary(profile))

    @commands.command(name="clearprofile")
    async def clear_profile(self, ctx: commands.Context):
        """Delete your saved role, job posting and resume."""
        deleted = await self.bot.db.delete_profile(ctx.author.id)
        await ctx.send("🗑️ Your practice setup was deleted." if deleted else "📋 You have no saved practice setup.")

    @commands.command(name="testvoice")
    async def test_voice(self, ctx: commands.Context):
        """Test if voice cog is loaded."""
        tts_status = "✅" if self.tts.available else "❌"
        llm_status = "✅" if self.openrouter_key else "❌"
        await ctx.send(f"✅ STARCoach voice cog active!\n• Role: `{self.bot.applicant_role_name}`\n• TTS: {tts_status}\n• LLM: {llm_status}")


def setup(bot):
    """Load the Voice cog."""
    bot.add_cog(VoiceCog(bot))
    logger.info("Voice cog loaded - STAR Interview Coach ready")
