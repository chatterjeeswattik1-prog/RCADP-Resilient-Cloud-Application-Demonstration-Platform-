#!/bin/bash
# Start nginx in the background
nginx -g "daemon off;" &
NGINX_PID=$!

# Command runner loop — checks /tmp/cmd every second
# When control panel writes a command to /tmp/cmd, this loop runs it
# as a proper child process of this init script
while true; do
    if [ -f /tmp/cmd ]; then
        CMD=$(cat /tmp/cmd)
        rm -f /tmp/cmd
        echo "Running: $CMD" >> /tmp/runner.log
        eval "$CMD" >> /tmp/stress.log 2>&1 &
    fi
    sleep 1
done
