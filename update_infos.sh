#!/bin/bash

SCRIPT_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

if [ "$1" != "--skip-annotations" ]; then
    echo "Updating annotations..."
    ./get_annotations.sh
fi
echo "Updating stats..."
python3 stats.py github > tas/stats.txt

