# Bash reads this in place of its personal rcfile for a devbox interactive launch.
export -n DEVBOX_BASH_RC
if [[ -r ~/.bashrc ]]; then
    . ~/.bashrc
fi
unset DEVBOX_BASH_RC
. /usr/local/libexec/devbox/agent-banner.sh
