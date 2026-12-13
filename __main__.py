import logging
import sys

from . import runner

logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")
sys.exit(runner.main(sys.argv))
