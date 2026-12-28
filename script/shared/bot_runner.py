import logging

from dotenv import load_dotenv


def setup_bot():
    load_dotenv()
    logging.basicConfig(format="%(levelname)s: %(message)s", level=logging.INFO)


def run_bot(job_fn, name: str = ""):
    try:
        job_fn()
    except Exception:
        logging.exception(f"Bot {name} failed")
        raise
