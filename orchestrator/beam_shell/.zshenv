# Keep a command that the caller put ahead of the pins, for example a test with a fake mix.
# .zprofile restores the pins in login shells, after /etc/zprofile reorders PATH.
if [[ $PATH == "$ORCH_BEAM_PATH":* ]]; then orch_restore=1; else orch_restore=; fi
if [[ -r "$ORCH_ZDOTDIR/.zshenv" ]]; then source "$ORCH_ZDOTDIR/.zshenv"; fi
if [[ -n $orch_restore && $PATH != "$ORCH_BEAM_PATH":* ]]; then export PATH="$ORCH_BEAM_PATH:$PATH"; fi
unset orch_restore
