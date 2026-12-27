#!/bin/bash

# Get result of latest optimisation run and add it to clipboard so it
# can be copied directly into libTAS

SCRIPT_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

EXTRACT_FOLDER="extract"

if [ $# -lt 1 ]; then
    # OPTIM_FILE="optimiser/wip/optim.ltm"
    OPTIM_FILE=$(ls -t optimiser/wip/*.ltm 2>/dev/null | head -n 1)
else
    if [ $# -ge 2 ]; then
        if [ $# -ge 3 ]; then
            if [ "$3" == "sess" -o "$3" == "s" ]; then
                param="session"
            else
                param="$3"
            fi
            OPTIM_FILE="optimiser/wip/$1_$2.$param.ltm"
        else
            OPTIM_FILE="optimiser/wip/$1_$2.ltm"
        fi
    else
        OPTIM_FILE="optimiser/wip/$1.ltm"
    fi
fi

echo "Getting $OPTIM_FILE"

tar xzf "$OPTIM_FILE" -C $EXTRACT_FOLDER
sed '0,/^|K20/d' "$EXTRACT_FOLDER/inputs" | xclip -selection clipboard


# Determine the level from the optimiser movie filename.
# Supports 88_0.ltm, 88-0.ltm and 88_0.session.ltm.
FILENAME=$(basename "$OPTIM_FILE" .ltm)

if [[ "$FILENAME" =~ ^([0-9]+-[0-9]+)($|[_.]) ]]; then
    LEVEL="${BASH_REMATCH[1]}"
else
    echo "Could not determine level from $FILENAME" >&2
    exit 1
fi

echo "Searching for level $LEVEL"

TARGET_MOVIE="/home/n_levels/$LEVEL.ltm"
CONTAINER=""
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
            echo "Multiple instances found for $LEVEL" >&2
            exit 1
        fi

        CONTAINER="$name"
    fi
done < <(docker ps --filter ancestor=libtas_n --format '{{.Names}}')

if [[ -z "$CONTAINER" ]]; then
    echo "No libTAS instance found for $LEVEL" >&2
    exit 1
fi

echo "Found $CONTAINER ($CONTROL_SOCKET)"

# Python client executed inside the matching container.
PYTHON_CODE=$(cat <<'PY'
import sys
import socket
import json
import re

# Convert libTAS keyboard input lines into JSON input objects.
frames = []

for line in sys.stdin:
    line = line.strip()

    if not line:
        continue

    if not line.startswith("|") or not line.endswith("|"):
        raise ValueError(f"Invalid frame: {line}")

    inputs = {"keys": []}

    for field in line.split("|"):
        if not field:
            continue

        if field.startswith("K"):
            inputs["keys"] = [
                int(key, 16)
                for key in field[1:].split(":")
                if key
            ]

        elif field.startswith("M"):
            x, y, mode, buttons, wheel = field[1:].split(":")

            mask = sum(
                1 << i
                for i, button in enumerate(buttons)
                if button != "."
            )

            mouse = {
                "x": int(x),
                "y": int(y),
                "mode": "relative" if mode == "R" else "absolute",
                "buttons": mask,
                "wheel": int(wheel)
            }

            # Omit neutral mouse inputs, since they are already
            # the default when replacing a frame.
            if field != "M0:0:A:.....:0":
                inputs["mouse"] = mouse

        else:
            raise ValueError(f"Unsupported input field: {field}")

    frames.append(inputs)

if not frames:
    raise RuntimeError("No inputs to paste")

with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
    sock.settimeout(60)
    sock.connect(sys.argv[1])

    stream = sock.makefile("rwb")

    def rpc(cmd, **kwargs):
        request = {"cmd": cmd, **kwargs}
        stream.write((json.dumps(request) + "\n").encode())
        stream.flush()

        line = stream.readline()
        if not line:
            raise ConnectionError("libTAS closed the connection")

        response = json.loads(line)

        if not response["ok"]:
            raise RuntimeError(response["error"])

        return response

    # Load savestate 1 and retrieve its frame number.
    state = rpc("load_state", slot=1)

    start = int(state["frame"])
    movie_length = int(state["movie_frames"])

    print(f"Loaded savestate 1 at frame {start}")

    if state["recording"] != 2:
        raise RuntimeError("libTAS must be in movie playback mode")

    if start + len(frames) > movie_length:
        raise RuntimeError("Replacement exceeds existing movie length")

    # The control API accepts at most 4096 frames per request.
    for offset in range(0, len(frames), 4096):
        chunk = frames[offset:offset + 4096]

        rpc(
            "replace_frames",
            start=start + offset,
            inputs=chunk
        )

    print(f"Pasted {len(frames)} frames starting at frame {start}")
PY
)

# Send the same inputs that were copied to the clipboard.
sed '0,/^|K20/d' "$EXTRACT_FOLDER/inputs" |
    docker exec -i "$CONTAINER" \
        python3 -c "$PYTHON_CODE" "$CONTROL_SOCKET"
