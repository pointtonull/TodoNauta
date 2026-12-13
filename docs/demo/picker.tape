# The picker demo in the README. From the repo root: vhs docs/demo/picker.tape
# It runs the installed tn on made-up projects (make_projects.py) in a throwaway HOME, so nothing of yours shows.

Output docs/demo/picker.gif

Require tn
Require fzf
Require git
Require nvim

Set Shell "bash"
Set FontSize 16
Set Width 1400
Set Height 820
Set Padding 20
Set TypingSpeed 90ms
Set WaitPattern /\$ ?$/

Hide
Type "python3 docs/demo/make_projects.py /tmp/tn-demo && export HOME=/tmp/tn-demo XDG_CONFIG_HOME=/tmp/tn-demo/.config XDG_CACHE_HOME=/tmp/tn-demo/.cache XDG_DATA_HOME=/tmp/tn-demo/.local/share XDG_STATE_HOME=/tmp/tn-demo/.local/state SHELL=/bin/bash EDITOR=nvim PS1='$ ' && unset FZF_DEFAULT_OPTS FZF_DEFAULT_COMMAND NO_COLOR && cd ~/Documents/Projects && clear"
Enter
Wait@60s
Show

Sleep 500ms
Type "tn"
Sleep 400ms
Enter
Sleep 3s

# the preview follows the cursor
Down
Sleep 1.5s
Down
Sleep 1.5s

# Right sorts by the next column, Tab reverses it
Right
Sleep 2s
Right
Sleep 2s
Tab
Sleep 2s

# typing filters by name, Enter opens the project's TODO.md
Type "wea"
Sleep 1.5s
Enter
Sleep 3s
Type ":q"
Sleep 300ms
Enter
Sleep 1.5s
