#!/bin/bash

SCRIPT_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"/../

set -euo pipefail

LEVEL_DIR="volume/n_levels"

# Levels to exclude
EXCLUDED=(
    "08-1"
    "19-3"
    "19-4"
    "20-3"
    "32-3"
    "44-4"
    "48-0"
    "49-0"
    "52-2"
    "52-4"
    "55-0"
    "55-1"
    "55-3"
    "56-3"
    "57-2"
    "60-1"
    "61-0"
    "61-2"
    "77-3"
    "80-2"
    "83-2"
    "84-1"
    "84-3"
    "86-3"
    "87-4"
    "89-4"
    "96-1"
    "97-2"
)


TO_FIX=(
    "03-3"
    "05-3"
    "06-1"
    "07-1"
    "09-1"
    "09-2"
    "09-3"
    "10-2"
    "11-0"
    "11-2"
    "13-0"
    "13-3"
    "15-1"
    "15-3"
    "16-0"
    "16-2"
    "17-0"
    "19-1"
    "21-1"
    "22-1"
    "23-2"
    "24-0"
    "24-4"
    "28-0"
    "29-0"
    "29-1"
    "29-4"
    "30-1"
    "30-2"
    "31-2"
    "31-4"
    "32-0"
    "32-2"
    "34-1"
    "34-3"
    "34-4"
    "35-0"
    "35-1"
    "36-0"
    "36-1"
    "36-2"
    "36-3"
    "39-1"
    "42-1"
    "42-2"
    "43-1"
    "45-0"
    "46-2"
    "46-3"
    "49-1"
    "50-0"
    "51-4"
    "52-0"
    "52-4"
    "53-0"
    "53-2"
    "54-4"
    "56-4"
    "57-1"
    "58-0"
    "62-3"
    "64-0"
    "64-1"
    "65-4"
    "66-0"
    "66-4"
    "68-0"
    "70-1"
    "70-4"
    "71-0"
    "71-4"
    "73-4"
    "74-0"
    "74-2"
    "74-3"
    "77-1"
    "77-4"
    "81-4"
    "84-2"
    "86-2"
    "90-0"
    "91-1"
    "92-2"
    "94-1"
    "97-3"
    "99-0"
)

is_excluded() {
    local level="$1"
    for excluded in "${EXCLUDED[@]}"; do
        [[ "$level" == "$excluded" ]] && return 0
    done
    return 1
}

is_tofix() {
    local level="$1"
    for tofix in "${TO_FIX[@]}"; do
        [[ "$level" == "$tofix" ]] && return 0
    done
    return 1
}

process_level() {
    local level="$1"
    if is_excluded "$level"; then
        echo "SKIP (excluded): $level"
    elif is_tofix "$level"; then
        echo "Fixing $level"
        python get_demo.py "$level" | ./start_tas_level.sh "$level" demo
    fi
    ./change_author.sh "$level" "$(python get_demo.py -a $level)"
    ./fix_ltm_inputs.sh  volume/n_levels/"$level".ltm
}

if [ $# -eq 0 ]; then
    echo "Usage: $0 LEVEL"
    exit 1
fi

if [ "$1" == "all" ]; then
    # Process every level from 00-0 through 99-4
    for n in {00..99}; do
        for sub in {0..4}; do
            process_level "$n-$sub"
        done
    done
    echo "Also run fix_game_hash.sh"
fi


echo "Done."
