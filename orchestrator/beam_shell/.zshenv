if [[ -r "$ORCH_ZDOTDIR/.zshenv" ]]; then source "$ORCH_ZDOTDIR/.zshenv"; fi
if [[ $PATH != "$ORCH_BEAM_PATH":* ]]; then export PATH="$ORCH_BEAM_PATH:$PATH"; fi
