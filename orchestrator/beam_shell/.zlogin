if [[ -r "$ORCH_ZDOTDIR/.zlogin" ]]; then source "$ORCH_ZDOTDIR/.zlogin"; fi
if [[ $PATH != "$ORCH_BEAM_PATH":* ]]; then export PATH="$ORCH_BEAM_PATH:$PATH"; fi
