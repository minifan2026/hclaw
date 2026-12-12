"""语音交互 —— TTS/ASR 抽象层。

诚实说明：hclaw 不打包任何模型权重（体积 + 授权 + AVX 都是坑）。
- TTS 默认走 Windows 自带 SAPI（中文语音由系统"讲述人/中文语音包"提供）。
- ASR 走外部命令/HTTP 接口，用户自己接 whisper.cpp、FunASR 或云端。
未配置时全部退化为 NullVoice，接口仍可调用，不抛异常。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


@dataclass
class SpeakResult:
    ok: bool
    engine: str
    detail: str = ""
    path: Optional[str] = None


class NullVoice:
    name = "null"

    def available(self) -> bool:
        return False

    def speak(self, text: str) -> SpeakResult:
        return SpeakResult(False, self.name, "未启用语音（voice.enabled=false）")

    def transcribe(self, wav_path: str | Path) -> str:
        raise RuntimeError("未配置 ASR 后端")


class SapiVoice(NullVoice):
    """Windows 内置 TTS，走 PowerShell 的 System.Speech，零依赖。"""

    name = "sapi"

    def __init__(self, rate: int = 0, volume: int = 100, voice_name: Optional[str] = None) -> None:
        self.rate = rate
        self.volume = volume
        self.voice_name = voice_name

    def available(self) -> bool:
        return sys.platform == "win32" and shutil.which("powershell") is not None

    def _script(self, text: str, out: Optional[Path]) -> str:
        sel = f"$s.SelectVoice('{self.voice_name}');" if self.voice_name else ""
        target = f"$s.SetOutputToWaveFile('{out.as_posix()}');" if out else "$s.SetOutputToDefaultAudioDevice();"
        safe = text.replace("'", "''")
        return (
            "Add-Type -AssemblyName System.Speech;"
            f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            f"$s.Rate = {self.rate}; $s.Volume = {self.volume}; {sel}"
            f"{target} $s.Speak('{safe}'); $s.Dispose();"
        )

    def speak(self, text: str) -> SpeakResult:
        if not self.available():
            return SpeakResult(False, self.name, "非 Windows 环境或缺少 PowerShell")
        out = Path(tempfile.gettempdir()) / "hclaw_tts.wav"
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", self._script(text, out)],
                check=True, capture_output=True, timeout=180,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return SpeakResult(True, self.name, path=str(out))
        except subprocess.CalledProcessError as exc:
            return SpeakResult(False, self.name, (exc.stderr or b"").decode("utf-8", "replace")[:300])
        except subprocess.TimeoutExpired:
            return SpeakResult(False, self.name, "TTS 超时")

    def voices(self) -> List[str]:
        script = ("Add-Type -AssemblyName System.Speech;"
                  "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                  "$s.GetInstalledVoices() | ForEach-Object { $_.VoiceInfo.Name }")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                                 capture_output=True, text=True, timeout=30)
            return [l.strip() for l in out.stdout.splitlines() if l.strip()]
        except Exception:
            return []


class CommandAsr(NullVoice):
    """外部 ASR 命令适配：命令读 wav 路径、输出识别文本到 stdout。"""

    name = "command-asr"

    def __init__(self, command: Optional[str] = None) -> None:
        self.command = command

    def available(self) -> bool:
        return bool(self.command)

    def speak(self, text: str) -> SpeakResult:
        return SpeakResult(False, self.name, "该后端仅支持识别")

    def transcribe(self, wav_path: str | Path) -> str:
        if not self.command:
            raise RuntimeError("未配置 ASR 命令（voice.asr_command）")
        cmd = self.command.replace("{wav}", str(wav_path))
        proc = subprocess.run(cmd.split(), capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"ASR 失败：{proc.stderr.strip()[:300]}")
        return proc.stdout.strip()


class VoiceEngine:
    def __init__(self, tts: Optional[Any] = None, asr: Optional[Any] = None, enabled: bool = False) -> None:
        self.tts = tts if (tts and tts.available()) else NullVoice()
        self.asr = asr if (asr and asr.available()) else NullVoice()
        self.enabled = enabled

    @classmethod
    def auto(cls, enabled: bool = False, asr_command: Optional[str] = None) -> "VoiceEngine":
        return cls(tts=SapiVoice(), asr=CommandAsr(asr_command), enabled=enabled)

    def speak(self, text: str) -> SpeakResult:
        if not self.enabled:
            return SpeakResult(False, "null", "语音未启用")
        return self.tts.speak(text)

    def transcribe(self, wav_path: str | Path) -> str:
        return self.asr.transcribe(wav_path)

    def stats(self) -> Dict[str, Any]:
        return {"enabled": self.enabled, "tts": type(self.tts).__name__,
                "asr": type(self.asr).__name__}
