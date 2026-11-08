"""modeldrift — provider-side model drift monitor.

Fixed probe set + fixed evals against provider models. Alert when
outputs shift beyond threshold, with the diff. Distinct from
promptregress: promptregress tests YOUR prompts; modeldrift monitors
THEIR models.
"""

__version__ = "0.4.0"
__author__ = "Calas Automations Inc."
