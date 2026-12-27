"""
Print one of the backend's contracts (api/contract.py): what it serves other services and what it sends
them, as OpenAPI. No server and no database.

    python scripts/export_contract.py backend > backend.json
    python scripts/export_contract.py backend-jobs > backend-jobs.json

CI publishes the output to the type registry (.github/workflows/contract.yml). It keeps the order the
models are written in, so the types generated from it read the same way.
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# Settings only need these to exist; their values are never used.
os.environ.setdefault("DATABASE_URL", "postgresql://x:x@localhost:5432/x")
os.environ.setdefault("CLERK_JWKS_URL", "https://fake.clerk.dev/.well-known/jwks.json")
os.environ.setdefault("CLERK_SECRET_KEY", "sk_test_fake")
os.environ.setdefault("PIPELINE_API_TOKEN", "export-only")

from api.contract import CONTRACTS  # noqa: E402

if len(sys.argv) != 2 or sys.argv[1] not in CONTRACTS:
    sys.exit(f"usage: python scripts/export_contract.py {'|'.join(CONTRACTS)}")
json.dump(CONTRACTS[sys.argv[1]](), sys.stdout, indent=2, ensure_ascii=False)
sys.stdout.write("\n")
