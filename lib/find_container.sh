#!/bin/bash

if [ $# -lt 1 ]; then
    echo "Usage: $0 LEVEL"
    exit 1
fi

level=$1
verbose=0
if [ "$2" == "-v" -o "$2" == "--verbose" ]; then
    verbose=1
fi

if [ $verbose -eq 1 ]; then
    echo "Searching for level $level"
fi

TARGET_MOVIE="/home/n_levels/$level.ltm"
CONTROL_SOCKET="/tmp/libtas-control/control.sock"

# Find a running libTAS instance with the matching movie argument.
while IFS= read -r name; do
    if docker exec "$name" sh -c '
        [ -S "$2" ] || exit 1

        for p in /proc/[0-9]*/cmdline; do
            args=$(tr "\000" "\n" 2>/dev/null < "$p") || continue
            exe=$(printf "%s\n" "$args" | head -n 1)

            [ "${exe##*/}" = "libTAS" ] || continue

            if printf "%s\n" "$args" | grep -Fxq -- "$1"; then
                exit 0
            fi
        done

        exit 1
    ' sh "$TARGET_MOVIE" "$CONTROL_SOCKET"; then

        if [[ -n "$CONTAINER" ]]; then
            if [ $verbose -eq 1 ]; then
                echo "Multiple instances found for $level" >&2
            fi
            exit 2
        fi

        CONTAINER="$name"
    fi
done < <(docker ps --filter ancestor=libtas_n --format '{{.Names}}')

if [[ -z "$CONTAINER" ]]; then
    if [ $verbose -eq 1 ]; then
        echo "No libTAS instance found for $level" >&2
    fi
    exit 3
fi

if [ $verbose -eq 1 ]; then
    echo "Found $CONTAINER ($CONTROL_SOCKET)"
else
    echo $CONTAINER
fi
