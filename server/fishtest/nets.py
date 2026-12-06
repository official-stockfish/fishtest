"""Check an uploaded net and store it, for the upload page and the API."""

from __future__ import annotations

import gzip
import hashlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from fishtest.schemas import net_name

if TYPE_CHECKING:
    from fishtest.actiondb import ActionDb
    from fishtest.rundb import RunDb

logger = logging.getLogger(__name__)

# A net of this size or larger is refused.
NETWORK_SIZE_MAX = 200_000_000

# Where nginx serves the stored nets from, each gzip-compressed.
NETS_DIR = Path("/var/www/fishtest/nn")


class NetRefused(Exception):
    """An upload that stored nothing: its reasons, and the HTTP status they map to."""

    def __init__(self, errors: list[str], status_code: int = 400) -> None:
        """Keep the reasons in the order a user reads them."""
        super().__init__("; ".join(errors))
        self.errors = errors
        self.status_code = status_code


def store_network(
    rundb: RunDb,
    actiondb: ActionDb,
    username: str,
    filename: str,
    network: bytes,
) -> None:
    """Store `network` as `filename`, uploaded by `username`, or raise NetRefused.

    The name holds the first 12 digits of the net's SHA-256, which is checked
    before the net is written and again on the written file. A name the database
    already holds is refused, and so is a file that exists.
    """
    if rundb.get_nn(filename):
        raise NetRefused([f"Network {filename} already exists"], 409)
    errors = []
    too_large = len(network) >= NETWORK_SIZE_MAX
    if too_large:
        errors.append("Network must be < 200MB")
    if not net_name.is_valid(filename):
        errors.append('Name must match "nn-[SHA256 first 12 digits].nnue"')
    net_hash = hashlib.sha256(network).hexdigest()
    if net_hash[:12] != filename[3:15]:
        errors.append(f"Wrong SHA256 hash: {net_hash[:12]} Filename: {filename[3:15]}")
    if errors:
        raise NetRefused(errors, 413 if too_large else 400)
    net_file_gz = NETS_DIR / f"{filename}.gz"
    try:
        with gzip.open(net_file_gz, "xb") as f:
            f.write(network)
    except FileExistsError:
        logger.exception("Network %s already uploaded", filename)
        raise NetRefused([f"Network {filename} already uploaded"], 409) from None
    except Exception:
        net_file_gz.unlink(missing_ok=True)
        logger.exception("Failed to write network %s", filename)
        raise NetRefused([f"Failed to write network {filename}"], 500) from None
    try:
        net_data = gzip.decompress(net_file_gz.read_bytes())
    except Exception:
        net_file_gz.unlink()
        logger.exception("Failed to read uploaded network %s", filename)
        raise NetRefused([f"Failed to read uploaded network {filename}"], 500) from None

    net_hash = hashlib.sha256(net_data).hexdigest()
    if net_hash[:12] != filename[3:15]:
        net_file_gz.unlink()
        raise NetRefused([f"Invalid hash for uploaded network {filename}"], 500)

    if rundb.get_nn(filename):
        raise NetRefused([f"Network {filename} already exists"], 409)

    rundb.upload_nn(username, filename)
    actiondb.upload_nn(username=username, nn=filename)
