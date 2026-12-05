# Security policy

## Report a vulnerability privately

Please do not open a public issue for a suspected vulnerability in
tokens-4-patches. Use GitHub's private vulnerability reporting instead: open
the [Security tab](https://github.com/tokens-4-patches/tokens-4-patches/security)
and choose **Report a vulnerability**.

Include as much of the following as you can:

- what the issue is and where it lives
- steps to reproduce it, or a proof of concept
- the impact you believe it has
- any suggested fix or mitigation

We will discuss the report in the private advisory and coordinate a fix before
public disclosure.

## Scope

tokens-4-patches is a self-hosted scanner and patch worker. Use it only on
repositories you own or are explicitly authorized to test.

If you found a vulnerability in a repository that tokens-4-patches scanned,
report it to that repository's maintainers or through their security policy,
not here.

## Supported versions

The project has no tagged releases; fixes land on `main`. Run the latest
checkout and `t4p deploy`.
