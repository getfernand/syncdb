# -*- coding:utf-8 -*-

from inspect import isawaitable
import datetime

from typing import Union


async def await_if_needed(handler, *args, **kwargs):
    result = handler(*args, **kwargs)
    if not isawaitable(result):
        return result

    return await result


def isoformat_compat(dt: Union[datetime.date, datetime.datetime]):
    """
    Returns a given datetime to a ISO 8601 format
    """
    if not dt:
        return None

    output = dt.isoformat()
    if output.endswith('+00:00'):
        output = output[:-6] + 'Z'

    if output.find('+') > -1:
        raise ValueError('Invalid timezone format, use UTC (Z) or none at all.')

    return output
