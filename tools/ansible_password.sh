#!/bin/sh
# Prints the Ansible Vault password. Ansible runs this because it is executable.
# "vault" stays out of the file name: .gitattributes would make git diff decrypt it.

service=homelab-ansible-vault

if [ -x /usr/bin/security ] &&
	password=$(/usr/bin/security find-generic-password -s "$service" -w 2>/dev/null); then
	printf '%s\n' "$password"
	exit
fi

root=$(cd "$(dirname "$0")/.." && pwd)
main=$(dirname "$(git -C "$root" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)")

for file in "$root/.vault_pass" "$main/.vault_pass"; do
	if [ -r "$file" ]; then
		exec cat "$file"
	fi
done

echo "No Ansible Vault password: no readable Keychain item '$service' and no .vault_pass file. See CONTRIBUTING.md." >&2
exit 1
