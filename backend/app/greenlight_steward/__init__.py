"""The Greenlight steward: a preset agent that runs AWS Greenlight for Agents.

The model (a managed Harness, ``presets.GREENLIGHT_STEWARD``) only proposes. Every
plugin action runs here, in the Launchpad backend, under the console's own AWS
identity, through a fixed tool surface (``commands``); the actions that approve a
policy set or change what is enforced run only after the user confirms them
(``changes``). A conversation acts on one scope: a gateway the workspace manages, or
the refund lab's (``scopes``). The plugin itself is never part of this repository: an operator
fetches it and names its folder in ``settings.greenlight_steward``.
"""
