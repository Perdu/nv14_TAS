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
