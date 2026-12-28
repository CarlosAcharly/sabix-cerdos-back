from decimal import Decimal

from django import template

register = template.Library()


@register.filter
def currency_units(cents):
    return Decimal(cents) / Decimal(100)
