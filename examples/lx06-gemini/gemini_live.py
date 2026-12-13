"""Google Gemini Live audio for the LX06 computer-side bridge.

The session pattern follows Del Wang's Open-XiaoAI Gemini example (MIT),
https://github.com/idootop/open-xiaoai/tree/main/examples/gemini
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

from google import genai
from google.genai import types

DEFAULT_MODEL = "gemini-4-live"
INPUT_FORMAT = "audio/pcm;rate=16000"
OUTPUT_BYTES_PER_SECOND = 24000 * 2
SMOKE_TIMEOUT = 25
SMOKE_MAX_BYTES = 8 * OUTPUT_BYTES_PER_SECOND
CONNECT_TIMEOUT = 8


def _client(api_key: str) -> genai.Client:
    if not api_key or not api_key.strip():
        raise ValueError("Set GEMINI_API_KEY before connecting to Gemini Live.")
    return genai.Client(
        api_key=api_key.strip(),
        http_options=types.HttpOptions(api_version="v1beta"),
    )


def _config(instruction: str) -> types.LiveConnectConfig:
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=instruction,
    )


def _audio(response: types.LiveServerMessage) -> bytes | None:
    data = response.data
    if data and len(data) % 2:
        raise ValueError("Gemini Live returned an incomplete PCM16 sample.")
    return data


async def converse(
    api_key: str,
    samples: AsyncIterator[bytes],
    play: Callable[[bytes], Awaitable[None]],
    *,
    model: str = DEFAULT_MODEL,
    instruction: str = "",
    voice: str = "",
) -> None:
    """Forward mic audio and play Gemini's 24 kHz mono PCM16 responses.

    The playback callback should enqueue each chunk promptly or await playback.
    Input is discarded while the callback runs and until queued playback ends.
    """
    loop = asyncio.get_running_loop()
    playback_ends = 0.0
    output_in_progress = False
    config = _config(
        (instruction or "请用简洁、自然的中文回答用户的问题。") +
        "仅在用户明确提出问题时回应。"
        "小爱同学、开始双子对话、结束双子对话均是设备控制口令，"
        "听到这些口令或设备自己的提示音时保持静默，不要问候、确认或道别。"
    )
    if voice:
        config.speech_config = types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
            )
        )
    # The speaker closes its audio pipes on a final local stop command.
    # Give this event time to arrive before the model completes that turn.
    config.realtime_input_config = types.RealtimeInputConfig(
        automatic_activity_detection=types.AutomaticActivityDetection(silence_duration_ms=800)
    )
    async with _client(api_key).aio as client:
        async with asyncio.timeout(CONNECT_TIMEOUT) as opening, client.live.connect(
            model=model, config=config
        ) as session:
            opening.reschedule(None)
            async def send_audio() -> None:
                async for sample in samples:
                    if not sample or output_in_progress or loop.time() < playback_ends:
                        continue
                    if len(sample) % 2:
                        raise ValueError("Microphone chunk contains an incomplete PCM16 sample.")
                    async with asyncio.timeout(CONNECT_TIMEOUT):
                        await session.send_realtime_input(
                            audio=types.Blob(data=sample, mime_type=INPUT_FORMAT),
                        )

            async def receive_audio() -> None:
                nonlocal playback_ends, output_in_progress
                while True:
                    received = False
                    async for response in session.receive():
                        received = True
                        chunk = _audio(response)
                        if not chunk:
                            continue
                        queued_start = max(loop.time(), playback_ends)
                        output_in_progress = True
                        try:
                            await play(chunk)
                            playback_ends = queued_start + len(chunk) / OUTPUT_BYTES_PER_SECOND
                        finally:
                            output_in_progress = False
                    if not received:
                        raise ConnectionError("Gemini Live closed the stream")

            tasks = [asyncio.create_task(send_audio()), asyncio.create_task(receive_audio())]
            try:
                completed, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                # A simultaneous microphone EOF and remote close is a local stop.
                if tasks[0] in completed:
                    tasks[0].result()
                else:
                    tasks[1].result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def smoke_test(api_key: str, *, model: str = DEFAULT_MODEL) -> bytes:
    """Ask for one short Chinese utterance and return raw 24 kHz mono PCM16."""
    output = bytearray()
    async with asyncio.timeout(SMOKE_TIMEOUT):
        async with _client(api_key).aio as client:
            async with client.live.connect(
                model=model,
                config=_config("用普通话只说用户指定的一句话。"),
            ) as session:
                await session.send_realtime_input(text="请只说：你好，小爱同学已连接。")
                async for response in session.receive():
                    chunk = _audio(response)
                    if chunk:
                        output.extend(chunk[: SMOKE_MAX_BYTES - len(output)])
                        if len(output) == SMOKE_MAX_BYTES:
                            break
    if not output:
        raise RuntimeError("Gemini Live ended the validation turn without returning audio.")
    return bytes(output)
