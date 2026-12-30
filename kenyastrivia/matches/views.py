import hashlib
import json

from django.core.serializers.json import DjangoJSONEncoder
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from users.permissions import IsAccount
from users.throttles import AnonThrottle, AtomicLimitsLast, AtomicScopedThrottle, UserThrottle

from . import services

# Creating and retrying a match queue model work, so their own limits must hold under a burst.
# AtomicLimitsLast asks the atomic one only once the floors have allowed the request.
ATOMIC_LIMITS = [AnonThrottle, UserThrottle, AtomicScopedThrottle]


def _body(request):
    return request.data if isinstance(request.data, dict) else {}


class CreateMatchView(AtomicLimitsLast, APIView):
    throttle_scope = "match_create"
    throttle_classes = ATOMIC_LIMITS

    def post(self, request):
        return Response(services.create_match(request.user), status=status.HTTP_201_CREATED)


class MatchStatusView(APIView):
    """The status poll. Send the last ETag back as If-None-Match: an unchanged answer is a
    bodiless 304 Not Modified. The ETag is a digest of the answer itself, so it changes
    whenever anything the phone is shown changes, whoever changed it (a turn, the worker)."""

    def get(self, request, match_id):
        payload = services.get_status(request.user, match_id)
        body = json.dumps(payload, sort_keys=True, cls=DjangoJSONEncoder).encode()
        etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
        if etag in (t.strip() for t in request.headers.get("If-None-Match", "").split(",")):
            return Response(status=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
        return Response(payload, headers={"ETag": etag})


class TeamNamesView(APIView):
    def post(self, request, match_id):
        return Response(services.submit_team_names(request.user, match_id, _body(request).get("names")))


class RetryView(AtomicLimitsLast, APIView):
    throttle_scope = "match_retry"  # a retry can queue model work
    throttle_classes = ATOMIC_LIMITS

    def post(self, request, match_id):
        return Response(services.retry(request.user, match_id))


class AbandonView(APIView):
    def post(self, request, match_id):
        return Response(services.abandon(request.user, match_id))


class StartTurnView(APIView):
    def post(self, request, match_id):
        return Response(services.start_turn(request.user, match_id), status=status.HTTP_201_CREATED)


class TurnCardView(APIView):
    def get(self, request, match_id, turn_id):
        return Response(services.get_turn_card(request.user, match_id, turn_id))


class SubmitTurnView(APIView):
    def post(self, request, match_id, turn_id):
        return Response(services.submit_turn(request.user, match_id, turn_id, request.data))


class ResumeView(APIView):
    def get(self, request):
        return Response(services.resume(request.user))


class HistoryView(APIView):
    permission_classes = [IsAccount]

    def get(self, request):
        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except ValueError:
            page = 1
        return Response(services.history(request.user, page))
