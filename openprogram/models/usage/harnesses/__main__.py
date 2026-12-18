"""One scan of the third-party harnesses' sessions, for the Worker's first one after a start."""
import logging

from . import scan

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    scan()
