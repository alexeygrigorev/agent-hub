"""Observe the exact stop receipt; an old terminal session row is insufficient."""
import re


def wait_for_confirmed_stop(session_ref, command_id, timeout, interval, *, wait_command, request):
    try:
        entry = wait_command(session_ref, command_id, timeout, interval)
    except ValueError as exc:
        # Intake 1c8d915e: a wait that ends before the host acknowledges is
        # pending, not proof the host is unreachable. Only the server's own
        # failed receipt may say stop_host_unreachable.
        reason = getattr(exc, 'code', None)
        if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', reason):
            reason = 'stop_hub_unreachable' if type(exc).__name__ == 'SessionTransportError' else 'stop_pending'
        raise ValueError(f'{reason}; command {command_id}; stop not yet confirmed; reconcile with commands before retrying') from None
    ack = entry.get('ack') or {}
    absent = ack.get('confirmed_absent') is True and ack.get('evidence') == 'native_absent'
    if (entry.get('state') != 'acked' or ack.get('outcome') != 'delivered'
            or not (ack.get('confirmed_exit') is True or absent)):
        reason = ack.get('reason') or entry.get('reason')
        if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', reason):
            reason = 'stop_' + str(entry.get('state', 'unconfirmed'))
        raise ValueError(f'{reason}; command {command_id}; stop was not confirmed')
    view = request('GET', '/api/sessions/' + session_ref)
    # Hub2 wraps the row in `session` and reports a finished-after-stop session as failed + stop_confirmed.
    view = view.get('session') if isinstance(view.get('session'), dict) else view
    if view.get('state') != 'stopped' and view.get('stop_confirmed') is not True:
        raise ValueError(f'stop_state_unconfirmed; command {command_id}; reconcile with commands')
    return view
