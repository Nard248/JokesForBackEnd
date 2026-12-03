from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from inbox.models import Notification
from inbox.serializers import NotificationSerializer

# Shape of one NotificationSerializer row. Declared inline (rather than pointing
# the schema at the serializer) because `actor`/`joke` are SerializerMethodFields
# that return a nested object or None — drf-spectacular would otherwise type them
# as plain strings, which is exactly the kind of wrong-but-compiling contract a
# generated client fails on at runtime.
_NOTIFICATION_SCHEMA = {
    'type': 'object',
    'properties': {
        'id': {'type': 'integer'},
        'verb': {
            'type': 'string',
            'enum': [choice for choice, _ in Notification.VERB_CHOICES],
        },
        'read': {'type': 'boolean'},
        'created_at': {'type': 'string', 'format': 'date-time'},
        # Verb-specific payload; empty object for verbs that carry no extra context.
        'data': {'type': 'object', 'additionalProperties': True},
        'actor': {
            'type': 'object',
            'nullable': True,  # null for system events (moderation)
            'properties': {
                'id': {'type': 'integer'},
                'name': {'type': 'string'},
                'username': {'type': 'string'},
            },
        },
        'joke': {
            'type': 'object',
            'nullable': True,
            'properties': {
                'id': {'type': 'integer'},
                'preview': {'type': 'string', 'description': 'First 60 characters of the joke text.'},
            },
        },
    },
}


class NotificationListView(APIView):
    """GET /notifications/ — the current user's notifications, newest first."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description='Page-number paginated, newest first. Fixed page size of 20.',
        parameters=[
            OpenApiParameter(name='page', type=int, description='1-based page number.'),
        ],
        responses={200: {'type': 'object', 'properties': {
            'count': {'type': 'integer'},
            'next': {'type': 'string', 'format': 'uri', 'nullable': True},
            'previous': {'type': 'string', 'format': 'uri', 'nullable': True},
            'results': {'type': 'array', 'items': _NOTIFICATION_SCHEMA},
        }}},
    )
    def get(self, request):
        qs = (
            Notification.objects.filter(recipient=request.user)
            .select_related('actor', 'joke')
        )
        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(qs, request, view=self)
        _fill_rejection_previews(page, request.user)
        return paginator.get_paginated_response(NotificationSerializer(page, many=True).data)


def _fill_rejection_previews(notifications, user):
    """Rejection notices filed before they carried `preview` (SWARM-019) get
    it from the author's own submission, in one query, without writing."""
    from jokes.models import JokeSubmission
    from jokes.signals import submission_preview

    wanted = {}
    for n in notifications:
        data = n.data if isinstance(n.data, dict) else None
        if n.verb != 'joke_rejected' or data is None or 'preview' in data:
            continue
        sid = data.get('submission_id')
        if isinstance(sid, int):
            wanted.setdefault(sid, []).append(n)
    if not wanted:
        return
    subs = JokeSubmission.objects.filter(pk__in=wanted, user=user).only('id', 'text', 'setup', 'lines')
    for sub in subs:
        for n in wanted[sub.pk]:
            n.data = {**n.data, 'preview': submission_preview(sub)}


class UnreadCountView(APIView):
    """GET /notifications/unread-count/ — badge count."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description="Number of the caller's unread notifications.",
        responses={200: {'type': 'object', 'properties': {
            'count': {'type': 'integer'},
        }}},
    )
    def get(self, request):
        count = Notification.objects.filter(recipient=request.user, read=False).count()
        return Response({'count': count})


class MarkAllReadView(APIView):
    """POST /notifications/mark-read/ — mark all of the user's notifications read."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description='Marks every unread notification read. Takes no request body.',
        request=None,
        responses={200: {'type': 'object', 'properties': {
            'marked': {'type': 'integer', 'description': 'How many rows were flipped to read.'},
        }}},
    )
    def post(self, request):
        marked = Notification.objects.filter(recipient=request.user, read=False).update(read=True)
        return Response({'marked': marked})
