import sys
from pathlib import Path

# Add project root directory to path
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from server import app, handler, application, init_db

init_db()

# Top-level exports for Vercel Python builder
app = app
handler = handler
application = application
