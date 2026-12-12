"""Shared host-side reservation guard for protected remote Auth lifecycles."""

REMOTE_AUTH_RESERVATION_ROOT = (
    "/var/lib/project-forge-protected/remote-auth/reservations"
)
REMOTE_AUTH_OWNER_ROOT = "/var/lib/project-forge-protected/remote-auth"
REMOTE_AUTH_PROTECTED_ROOT = "/var/lib/project-forge-protected"

REMOTE_AUTH_RESERVATION_GUARD = r'''
REMOTE_AUTH_RESERVATION_ROOT="__REMOTE_AUTH_RESERVATION_ROOT__"
REMOTE_AUTH_OWNER_ROOT="__REMOTE_AUTH_OWNER_ROOT__"
REMOTE_AUTH_PROTECTED_ROOT="__REMOTE_AUTH_PROTECTED_ROOT__"
remote_auth_refuse_reserved() {
    local app="$1" environment="$2" component mode marker owner_slot
    [[ "$app" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ &&
       "$environment" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || {
        echo "Remote protected Auth reservation scope is invalid." >&2
        exit 78
    }

    for component in "$REMOTE_AUTH_PROTECTED_ROOT" "$REMOTE_AUTH_OWNER_ROOT"; do
        [[ ! -L "$component" ]] || {
            echo "Remote protected Auth reservation storage is linked; refusing the operation." >&2
            exit 78
        }
        [[ -e "$component" ]] || return 0
        [[ -d "$component" && "$(stat -c '%u:%g' -- "$component" 2>/dev/null)" == "0:0" ]] || {
            echo "Remote protected Auth reservation storage is unsafe; refusing the operation." >&2
            exit 78
        }
        mode="$(stat -c '%a' -- "$component" 2>/dev/null)" || {
            echo "Remote protected Auth reservation storage is uninspectable." >&2
            exit 78
        }
        [[ "$mode" == "700" ]] || {
            echo "Remote protected Auth reservation storage permissions are unsafe." >&2
            exit 78
        }
    done

    # A known owner slot is independent evidence of protected custody.
    # Do not treat a missing reservation index or marker as legacy admission.
    component="$REMOTE_AUTH_OWNER_ROOT/owners"
    if [[ -e "$component" || -L "$component" ]]; then
        [[ ! -L "$component" && -d "$component" &&
           "$(stat -c '%u:%g:%a' -- "$component" 2>/dev/null)" == "0:0:700" ]] || {
            echo "Remote protected Auth owner index is unsafe." >&2
            exit 78
        }
        owner_slot="$component/$app--$environment"
        if [[ -e "$owner_slot" || -L "$owner_slot" ]]; then
            echo "Protected remote Auth owns $app--$environment; generic effects are blocked." >&2
            exit 78
        fi
    fi

    component="$REMOTE_AUTH_RESERVATION_ROOT"
    [[ ! -L "$component" ]] || {
        echo "Remote protected Auth reservation index is linked; refusing the operation." >&2
        exit 78
    }
    [[ -e "$component" ]] || return 0
    [[ -d "$component" && "$(stat -c '%u:%g' -- "$component" 2>/dev/null)" == "0:0" &&
       "$(stat -c '%a' -- "$component" 2>/dev/null)" == "700" ]] || {
        echo "Remote protected Auth reservation index is unsafe; refusing the operation." >&2
        exit 78
    }
    [[ "$(realpath -m -- "$component" 2>/dev/null)" == "$component" ]] || {
        echo "Remote protected Auth reservation index has a linked ancestor." >&2
        exit 78
    }
    marker="$REMOTE_AUTH_RESERVATION_ROOT/$app--$environment"
    if [[ -e "$marker" || -L "$marker" ]]; then
        echo "Protected remote Auth reserves $app--$environment; generic effects are blocked." >&2
        exit 78
    fi
}
'''


def render_remote_auth_reservation_guard() -> str:
    return (
        REMOTE_AUTH_RESERVATION_GUARD
        .replace("__REMOTE_AUTH_RESERVATION_ROOT__", REMOTE_AUTH_RESERVATION_ROOT)
        .replace("__REMOTE_AUTH_OWNER_ROOT__", REMOTE_AUTH_OWNER_ROOT)
        .replace("__REMOTE_AUTH_PROTECTED_ROOT__", REMOTE_AUTH_PROTECTED_ROOT)
    )
