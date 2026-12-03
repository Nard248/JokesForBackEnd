"""Pagination classes for list endpoints whose clients pick their page size."""
from rest_framework.pagination import PageNumberPagination


class ClientSizedPagination(PageNumberPagination):
    """The project default (10 per page) plus an optional ``?page_size=``.

    The global ``PageNumberPagination`` has no ``page_size_query_param``, so a
    client asking for ``page_size=100`` silently got 10 rows: the Studio list
    showed 10 of a creator's 19 entries and wrong tab counts (UXC-006). The
    default stays 10, so callers that send no param see no change; a request
    above ``max_page_size`` is capped, never rejected.
    """

    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100
