import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PIPELINE_DIR = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    anthropic_api_key: str
    transcribe_base_url: str
    transcribe_api_key: str
    transcribe_model: str
    craig_dir: Path
    craig_url: str
    data_repo_url: str
    data_repo_dir: Path
    work_dir: Path
    poll_seconds: int
    discord_bot_token: str
    process_on: str


def load() -> Config:
    load_dotenv(PIPELINE_DIR / '.env')

    def need(name: str) -> str:
        value = os.environ.get(name, '').strip()
        if not value:
            raise SystemExit(f'{name} is missing from pipeline/.env')
        return value

    process_on = os.environ.get('PROCESS_ON', 'github').strip().lower()
    cfg = Config(
        # Only the laptop needs the Claude key when it does the writing itself.
        anthropic_api_key=need('ANTHROPIC_API_KEY') if process_on == 'laptop' else os.environ.get('ANTHROPIC_API_KEY', '').strip(),
        transcribe_base_url=os.environ.get('TRANSCRIBE_BASE_URL', 'https://api.groq.com/openai/v1').rstrip('/'),
        transcribe_api_key=os.environ.get('TRANSCRIBE_API_KEY', '').strip(),
        transcribe_model=os.environ.get('TRANSCRIBE_MODEL', 'whisper-large-v3-turbo').strip(),
        craig_dir=Path(need('CRAIG_DIR')),
        craig_url=os.environ.get('CRAIG_URL', 'http://127.0.0.1:9100').rstrip('/'),
        data_repo_url=need('DATA_REPO_URL'),
        data_repo_dir=Path(need('DATA_REPO_DIR')),
        work_dir=Path(need('WORK_DIR')),
        poll_seconds=int(os.environ.get('POLL_SECONDS', '60')),
        discord_bot_token=os.environ.get('DISCORD_BOT_TOKEN', '').strip(),
        process_on=process_on,
    )
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    return cfg
