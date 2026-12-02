import os
import pwd
import sys
from pathlib import Path


DATA_DIR = Path("/data")


def main() -> None:
    app_user = pwd.getpwnam("app")
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    os.chown(DATA_DIR, app_user.pw_uid, app_user.pw_gid)
    for root, directories, files in os.walk(DATA_DIR):
        for name in (*directories, *files):
            os.chown(
                Path(root) / name,
                app_user.pw_uid,
                app_user.pw_gid,
                follow_symlinks=False,
            )

    os.setgroups([])
    os.setgid(app_user.pw_gid)
    os.setuid(app_user.pw_uid)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
