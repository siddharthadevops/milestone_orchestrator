if [[ -r "$ORCH_ZDOTDIR/.zshrc" ]]; then source "$ORCH_ZDOTDIR/.zshrc"; fi
if [[ $PATH != "$ORCH_BEAM_PATH":* ]]; then export PATH="$ORCH_BEAM_PATH:$PATH"; fi
