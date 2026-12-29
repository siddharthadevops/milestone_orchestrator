# Keep the order received, because the caller may put its own command first, for example a
# test with a stand-in mix. The startup file can only add directories behind. Login and
# interactive shells put the pins first again in .zprofile, .zshrc and .zlogin.
ORCH_CALLER_PATH=$PATH
if [[ -r "$ORCH_ZDOTDIR/.zshenv" ]]; then source "$ORCH_ZDOTDIR/.zshenv"; fi
ORCH_NEW_PATH=$PATH:
PATH=$ORCH_CALLER_PATH
while [ -n "$ORCH_NEW_PATH" ]; do
  case ":$PATH:" in
    *":${ORCH_NEW_PATH%%:*}:"*) ;;
    *) PATH="$PATH:${ORCH_NEW_PATH%%:*}" ;;
  esac
  ORCH_NEW_PATH=${ORCH_NEW_PATH#*:}
done
export PATH
unset ORCH_CALLER_PATH ORCH_NEW_PATH
