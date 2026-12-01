#!/bin/sh
# Plain interactive launches use the devbox rcfile after Bash reads its system rc.
# Keep login shells, scripts and explicit Bash options on their native startup path.
if [ -t 0 ] && [ -t 1 ] && { [ "$#" -eq 0 ] || { [ "$#" -eq 1 ] && [ "$1" = -i ]; }; }; then
    DEVBOX_BASH_RC=1 exec /bin/bash --rcfile /usr/local/libexec/devbox/bashrc -i
fi
exec /bin/bash "$@"
