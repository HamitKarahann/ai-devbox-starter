# Sourced by the system interactive rcfiles and the devbox Bash launcher.
case $- in *i*) ;; *) return 0 ;; esac
if [ ! -t 0 ] || [ ! -t 1 ] || [ -n "${BASH_EXECUTION_STRING:-}${ZSH_EXECUTION_STRING:-}" ] ||
    [ -n "${_devbox_agent_prompt_registered:-}" ]; then
    return 0
fi

if [ -n "${BASH_VERSION:-}" ]; then
    # The launcher sources this file again after the personal rcfile. For a
    # direct system Bash or a login shell, display it during native startup.
    [ "${DEVBOX_BASH_RC:-}" != 1 ] || return 0
    _devbox_agent_prompt_registered=1
    /usr/local/bin/devbox-agents
else
    _devbox_agent_prompt_registered=1
    _devbox_show_agent_table() {
        add-zsh-hook -d precmd _devbox_show_agent_table
        /usr/local/bin/devbox-agents
    }
    autoload -Uz add-zsh-hook
    add-zsh-hook precmd _devbox_show_agent_table
fi
