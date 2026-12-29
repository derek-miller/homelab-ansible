Installing requirements into active virtualenv
==============================================

To install requirements after cloning/pulling the repo:

    make after-git-pull

Compiling requirements
======================

To (re-)compile `requirements.txt`:

    make -B requirements.txt

To actually upgrade the newest versions of unpinned packages:

    make -B requirements.txt UPGRADE=1

`make init` installs pip, setuptools, wheel and pip-tools from
`requirements-init.txt`, locked the same way:

    make -B requirements-init.txt UPGRADE=1

Running locally
===============

    make bootstrap hosts=<new-host> user=<your-local-user>
    make run
    make run hosts=<host>

Setting up Ansible Vault
------------------------

`tools/ansible_password.sh` gives Ansible the vault password. It reads the macOS
Keychain first, then `.vault_pass` in the checkout, then `.vault_pass` in the main
checkout when run from a worktree.

On a Mac, add the password to the Keychain. The command asks for it, so it stays
out of the shell history and the process list:

    security add-generic-password -U -a "$USER" -s homelab-ansible-vault -w

Anything running as you can then read it without a prompt, as with a file. Add
`-T ""` before `-w` to have macOS ask on every read instead; one `git diff` or
`make run` reads it several times.

Elsewhere, and over SSH, where the Keychain is usually locked, use the file:

    install -m 0600 /dev/null .vault_pass
    pbpaste > .vault_pass

Check it with `make known-hosts`, which fails if the password is missing or wrong.
`make vault-diff` hides decryption errors.

To have `git diff` decrypt vaulted files:

    git config diff.ansible-vault.textconv 'ansible-vault view --vault-id=tools/ansible_password.sh'

Passing Ansible flags
---------------------

To provision and pass ansible flags:

    make run ansible_flags='--skip-tags=common,base --tags=vnc'
    make run tags=vnc  # shorthand for the above command
    make run hosts=raspi1  # shorthand for passing the --limit flag

(Re)installing third-party roles
--------------------------------

To (re-)install them:

    make galaxy-install

Nothing comes from the Ansible Galaxy server. The Docker role and the Tailscale
collection come from GitHub, pinned to a commit in `playbooks/roles/requirements.yml`
and `playbooks/collections/requirements.yml`; change the pin there to upgrade. The
`community.*` and `ansible.posix` collections come with the `ansible` package in
`requirements.txt`.
