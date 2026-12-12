source "$(dirname "$0")/env.sh"
export XDG_CONFIG_HOME=$L/config XDG_DATA_HOME=$L/data DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns
exec dockerd-rootless.sh --data-root="$L/engine" --bridge=none --iptables=false --ip6tables=false
