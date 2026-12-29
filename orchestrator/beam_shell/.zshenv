# Keep the order received, because the caller may put its own command first, for example a
# test with a stand-in mix. The startup file can only add directories behind. Login and
# interactive shells put the pins first again in .zprofile, .zshrc and .zlogin.
ORCH_CALLER_PATH=$PATH
if [[ -r "$ORCH_ZDOTDIR/.zshenv" ]]; then source "$ORCH_ZDOTDIR/.zshenv"; fi
case ":$PATH:" in
  ":$ORCH_CALLER_PATH:"*) ;;
  *":$ORCH_CALLER_PATH:"*)
    ORCH_ADDED_PATH=":$PATH:"
    ORCH_ADDED_PATH="${ORCH_ADDED_PATH%%":$ORCH_CALLER_PATH:"*}:${ORCH_ADDED_PATH#*":$ORCH_CALLER_PATH:"}"
    ORCH_ADDED_PATH=${ORCH_ADDED_PATH#:}
    export PATH="$ORCH_CALLER_PATH:${ORCH_ADDED_PATH%:}"
    ;;
  *) export PATH="$ORCH_CALLER_PATH:$PATH" ;;
esac
unset ORCH_CALLER_PATH ORCH_ADDED_PATH
