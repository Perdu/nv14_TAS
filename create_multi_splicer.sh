#!/bin/bash

SCRIPT_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

set -euo pipefail

# Usage: ./create_multi_splicer.sh 88-4|884
# Run from the directory containing volume/, or set SPLICES_ROOT.
if [[ $# -ne 1 ]]; then
    echo "Usage: $0 LEVEL (e.g. 88-4 or 884)" >&2
    exit 1
fi

level="$1"

if [[ $level =~ ^[0-9]{3}$ ]]; then
    level="${level:0:2}-${level:2:1}"
fi

if [[ ! $level =~ ^[0-9]+-[0-9]+$ ]]; then
    echo "Usage: $0 LEVEL (e.g. 88-4 or 884)" >&2
    exit 1
fi

splice_dir="${SPLICES_ROOT:-volume/splices}/$level"
output="$splice_dir/multi-splicer.toml"

if [[ ! -d $splice_dir ]]; then
    echo "Error: directory not found: $splice_dir" >&2
    exit 1
fi
if [[ ! -f $splice_dir/end.txt ]]; then
    echo "Error: $splice_dir/end.txt not found" >&2
    exit 1
fi

shopt -s nullglob
numbers=()
for file in "$splice_dir"/*.txt; do
    name=${file##*/}
    name=${name%.txt}
    if [[ $name =~ ^[0-9]+$ ]]; then
        numbers+=("$name")
    fi
done
shopt -u nullglob

if (( ${#numbers[@]} > 0 )); then
    mapfile -t numbers < <(
        printf '%s\n' "${numbers[@]}" | LC_ALL=C sort -n
    )
fi

{
    printf '[multi-splicer]\nsplice-files = ['
    for name in "${numbers[@]}"; do
        printf '"%s", ' "$name"
    done
    printf '"end"]\n'
} > "$output"

echo "Created $output (${#numbers[@]} numbered splices + end)"

# Run check immediately
docker run --rm -it -e DISPLAY=$DISPLAY -v /tmp/.X11-unix:/tmp/.X11-unix -v $HOME/.Xauthority:/root/.Xauthority:rw --net=host -v $SCRIPT_DIR/volume:/srv/ -v $SCRIPT_DIR/optimiser/:/srv/optimiser/ -v $SCRIPT_DIR/external/:/srv/external/ libtas_optimiser python3 tas.py check $level

echo "Commit? (y/N)"
read ans
if [ "$ans" == "y" ]; then
    git add volume/splices/$level/ volume/n_levels/$level.ltm && git ci -m "Add splice files for $level"
    if ! grep -qF -- "$level" optimiser/todo.txt; then
        echo "m $level --auto-runs 2 --splice-speed slow --splice-each-best" >> optimiser/todo.txt
    fi
fi
