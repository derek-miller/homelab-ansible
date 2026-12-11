#!/bin/sh
# The gardener's kubectl: get, describe and logs with the flags below, against this cluster as its
# own ServiceAccount. Anything else, such as --server, would let it send requests elsewhere.
case "$1" in
    get | describe | logs) ;;
    *)
        echo "kubectl: only get, describe and logs are allowed" >&2
        exit 1
        ;;
esac
for arg in "$@"; do
    case "$arg" in
        -*)
            case "$arg" in
                -n | -n* | --namespace | --namespace=* | -A | --all-namespaces | -o | -o* | --output | --output=* | \
                    -l | -l* | --selector | --selector=* | --field-selector | --field-selector=* | -L | -L* | \
                    --label-columns | --label-columns=* | --show-labels | --sort-by | --sort-by=* | --no-headers | \
                    --show-events=* | -c | -c* | --container | --container=* | --all-containers | --tail | --tail=* | \
                    --since | --since=* | --since-time | --since-time=* | -p | --previous | --timestamps | --prefix) ;;
                *)
                    echo "kubectl: $arg is not allowed" >&2
                    exit 1
                    ;;
            esac
            ;;
    esac
done
exec env -i HOME=/tmp KUBERNETES_SERVICE_HOST=kubernetes.default.svc KUBERNETES_SERVICE_PORT=443 \
    /usr/local/lib/kubectl/kubectl "$@"
