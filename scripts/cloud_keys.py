"""Generate independent values locally, never at build or server startup."""

import secrets
import argparse
import hashlib

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--team",
        action="store_true",
        help="Generate the one-time staff enrollment invitation and the Render hash",
    )
    args = parser.parse_args()
    print("Keep these in a password manager. Never commit or share this output.")
    if args.team:
        invite = "inv_" + secrets.token_urlsafe(32)
        print("First administrator invitation (enter on the staff page only)\n" + invite)
        print("DISHA_ADMIN_INVITE_HASH=" + hashlib.sha256(invite.encode()).hexdigest())
    else:
        print("DISHA_ACCESS_CODE=dpc_" + secrets.token_urlsafe(32))
    print("DISHA_EDGE_SECRET=" + secrets.token_urlsafe(32))
