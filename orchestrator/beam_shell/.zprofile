if [[ -r "$ORCH_ZDOTDIR/.zprofile" ]]; then source "$ORCH_ZDOTDIR/.zprofile"; fi
if [[ $PATH != "$ORCH_BEAM_PATH":* ]]; then export PATH="$ORCH_BEAM_PATH:$PATH"; fi
