import React from 'react';
import { Stepper as AkselStepper } from '@navikt/ds-react';

/**
 * Aksel's Stepper only renders a number, checkmark or the step text inside the
 * step.  This wrapper adds a `working` prop that puts the spinner on the circle
 * itself, so a running step reads as one control instead of a spinner beside
 * the label.  The visual state is a `data-working` attribute, which CSS uses.
 */
export function WorkingStepper({ className = '', ...props }) {
  return <AkselStepper className={`working-stepper ${className}`.trim()} {...props}/>;
}

WorkingStepper.Step = function Step({ working = false, ...props }) {
  return <AkselStepper.Step {...props} data-working={working ? 'true' : undefined}/>;
};
