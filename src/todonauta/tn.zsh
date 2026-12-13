# The zsh function `tn`: a child process cannot `cd` its parent, so this runs the command, cds the shell into the
# project it picked, opens that project's TODO.md and relaunches Claude when the editor leaves a hand-off.
# Put `eval "$(tn shell zsh)"` in ~/.zshrc; the text is todonauta/tn.zsh.
tn() {
    # The list and this printer never leave a directory to cd into: no files, no loop.
    if [[ $1 == (todo|shell) ]]; then
        command tn "$@"
        return
    fi
    local cd_file handoff mode_file resume_file dir rc task_prompt mode resume  # not `prompt`: in zsh that is PS1, even when local
    local -a claude_args
    cd_file=$(mktemp) && handoff=$(mktemp) && mode_file=$(mktemp) && resume_file=$(mktemp) || return 1
    TN_CD_FILE=$cd_file command tn "$@"
    rc=$?
    dir=$(<$cd_file)
    rm -f $cd_file
    if (( rc == 0 )) && [[ -n $dir ]]; then
        cd "$dir"
        (( $+functions[iterm2_print_state_data] )) && iterm2_print_state_data
        # The iTerm2 tab reads idle while the project is open (the move is yours) and working once you leave it;
        # in the background, so the editor never waits on iTerm2
        [[ -n $ITERM_SESSION_ID ]] && { command tn tab idle &! }
        while true; do
            # `=` splits $EDITOR into words, as zsh does not on its own: EDITOR="nvim -p" would be one command name
            TN_HANDOFF_FILE=$handoff TN_HANDOFF_MODE_FILE=$mode_file TN_HANDOFF_RESUME_FILE=$resume_file ${=EDITOR:-nvim} TODO.md
            [[ -s $handoff ]] || break
            task_prompt=$(<$handoff)
            mode=$(<$mode_file)  # ,mtp leaves "plan" here (the permission mode); ,mta leaves it empty
            resume=$(<$resume_file)  # a session id when the task already has a session to reopen, else empty
            : >| $handoff
            : >| $mode_file
            : >| $resume_file
            claude_args=()
            [[ -n $mode ]] && claude_args=(--permission-mode $mode)
            if [[ -n $resume ]]; then
                claude $claude_args --resume $resume
            else
                claude $claude_args "$task_prompt"
            fi
        done
        [[ -n $ITERM_SESSION_ID ]] && { command tn tab working &! }
    fi
    rm -f $handoff $mode_file $resume_file
    return $rc
}

# Tab completion: `tn` answers itself (`_TN_COMPLETE=zsh_complete`, todonauta/completion.py) in click's protocol. `env` runs the
# command, never the function above. The matcher on the plain words is case-insensitive, so `tn open t<tab>` completes `TodoNauta`;
# click's own zsh script has none and would paste the name after the typed `t`. `compdef` exists once compinit has run: put the
# eval after it (after oh-my-zsh is sourced), or the registration is skipped.
_tn() {
    local -a completions completions_with_descriptions response
    local type key descr
    (( $+commands[tn] )) || return 1
    response=("${(@f)$(env COMP_WORDS="${words[*]}" COMP_CWORD=$((CURRENT-1)) _TN_COMPLETE=zsh_complete tn)}")
    for type key descr in ${response}; do
        if [[ $type == plain ]]; then
            if [[ $descr == _ ]]; then
                completions+=("$key")
            else
                completions_with_descriptions+=("$key":"$descr")
            fi
        elif [[ $type == dir ]]; then
            _path_files -/
        elif [[ $type == file ]]; then
            _path_files -f
        fi
    done
    if [[ -n $completions_with_descriptions ]]; then
        _describe -V unsorted completions_with_descriptions -U
    fi
    if [[ -n $completions ]]; then
        compadd -M 'm:{[:lower:][:upper:]}={[:upper:][:lower:]}' -V unsorted -a completions
    fi
}
(( $+functions[compdef] )) && compdef _tn tn
