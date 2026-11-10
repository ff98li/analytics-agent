"""Chain of workflows on Lumilake's dynamic driver (release chain1).

A trajectory is a sequence of step plans (``dynamic-chain-step/v1``).  Each
step is a typed logical DAG in the ``dynamic-plan/v1`` vocabulary; a
``continue`` step materializes one intermediate relation that later steps read
with ``scan chain.s<step>_<name>``, and the ``final`` step binds the outputs.
The adapter in :mod:`analytics_agent.chain.adapter` answers Lumilake's
``driver.api`` planner calls with the compiled SQL of each step.

Nothing in :mod:`analytics_agent.dynamic` is changed by this package.
"""
