#!/bin/bash

SCRIPT_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

if [ $# -lt 1 ]; then
    echo "Usage: $0 LEVEL"
    exit 1
fi

CONTAINER=$(lib/find_container.sh $1)

docker exec -i "$CONTAINER" /home/get_sol_file.sh

docker run --rm -it -e DISPLAY=$DISPLAY -v /tmp/.X11-unix:/tmp/.X11-unix -v $HOME/.Xauthority:/root/.Xauthority:rw --net=host -v $SCRIPT_DIR/:/home/ nv14_project:latest python3 sol_to_demo.py --save -o 8 "$1" && \
   git add volume/splices/"$1"/ volume/n_levels/"$1".ltm && \
   git ci -pm "$1: $2" -e && \
   git add volume/splices/$1/ volume/n_levels/$1.ltm && \
   sed -i "/$1/d" optimiser/done.txt && \
   ./encode.sh -l -n $1
