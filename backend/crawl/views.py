import csv
import time

from django.http import FileResponse, Http404, HttpResponse
from django.utils import timezone
from django.db.models import Count, Sum, Q
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response

from .filters import PageFilter
from .models import Domain, Page, ExportJob
from .providers import (
    fetch_domain_authority,
    fetch_backlink_count,
    fetch_page_seo_score,
)
from .serializers import (
    DomainListSerializer,
    DomainDetailSerializer,
    PageListSerializer,
    PageDetailSerializer,
    ExportJobSerializer,
)

_SYNC_EXPORT_ROW_LIMIT = 500


class DomainViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Domain.objects.annotate(page_count=Count('pages')).order_by('host')

    def get_serializer_class(self):
        if self.action == 'list':
            return DomainListSerializer
        return DomainDetailSerializer

    @action(detail=True, methods=['get'])
    def insights(self, request, pk=None):
        domain = self.get_object()

        if domain.authority_score is None:
            score = fetch_domain_authority(domain.host)
            domain.authority_score = score
            domain.authority_fetched_at = timezone.now()
            domain.save(update_fields=['authority_score', 'authority_fetched_at'])

        return Response({
            'domain': domain.host,
            'authority_score': domain.authority_score,
            'fetched_at': domain.authority_fetched_at,
        })

    @action(detail=True, methods=['get'])
    def backlinks(self, request, pk=None):
        domain = self.get_object()

        if domain.backlink_count is None:
            count = fetch_backlink_count(domain.host)
            domain.backlink_count = count
            domain.backlinks_fetched_at = timezone.now()
            domain.save(update_fields=['backlink_count', 'backlinks_fetched_at'])

        return Response({
            'domain': domain.host,
            'backlink_count': domain.backlink_count,
            'fetched_at': domain.backlinks_fetched_at,
        })


class PageViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Page.objects.select_related('domain').order_by('-fetched_at')
    filter_backends = [DjangoFilterBackend]
    filterset_class = PageFilter

    def get_serializer_class(self):
        if self.action == 'list':
            return PageListSerializer
        return PageDetailSerializer

    @action(detail=True, methods=['get'], url_path='seo-score')
    def seo_score(self, request, pk=None):
        page = self.get_object()

        score = fetch_page_seo_score(page.url)
        page.seo_score = score
        page.seo_fetched_at = timezone.now()
        page.save(update_fields=['seo_score', 'seo_fetched_at'])

        return Response({
            'page': page.url,
            'seo_score': page.seo_score,
            'fetched_at': page.seo_fetched_at,
        })


class ExportJobViewSet(viewsets.ModelViewSet):
    queryset = ExportJob.objects.all()
    serializer_class = ExportJobSerializer
    http_method_names = ['get', 'post', 'head', 'options']

    def create(self, request, *args, **kwargs):
        from .tasks import build_export

        filter_params = request.data.get('filter_params') or {}

        qs = Page.objects.select_related('domain').all()
        if 'domain' in filter_params:
            qs = qs.filter(domain_id=filter_params['domain'])
        if 'http_status' in filter_params:
            qs = qs.filter(http_status=filter_params['http_status'])
        if 'language' in filter_params:
            qs = qs.filter(language=filter_params['language'])
        if 'search' in filter_params:
            search = filter_params['search']
            qs = qs.filter(title__icontains=search) | qs.filter(url__icontains=search)

        row_count = qs.count()

        if row_count <= _SYNC_EXPORT_ROW_LIMIT:
            filename = f'export_{int(time.time())}.csv'
            response = HttpResponse(content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            writer = csv.writer(response)
            writer.writerow(['url', 'host', 'http_status', 'title', 'language', 'fetched_at'])
            for page in qs.iterator():
                writer.writerow([
                    page.url, page.domain.host, page.http_status,
                    page.title, page.language or '', page.fetched_at.isoformat(),
                ])
            return response

        job = ExportJob.objects.create(filter_params=filter_params)
        build_export.delay(job.id)
        serializer = ExportJobSerializer(job)
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        job = self.get_object()
        if job.status != 'completed' or not job.file_path:
            return Response({'detail': 'export not ready'}, status=status.HTTP_409_CONFLICT)
        try:
            return FileResponse(open(job.file_path, 'rb'), as_attachment=True, filename='export.csv')
        except FileNotFoundError:
            raise Http404('export file missing')


def stats_view(request):
    """Dashboard KPIs."""
    from django.http import JsonResponse

    total_domains = Domain.objects.count()

    page_agg = Page.objects.aggregate(
        total_pages=Count('id'),
        pages_2xx=Count('id', filter=Q(http_status__gte=200, http_status__lt=300)),
        pages_4xx=Count('id', filter=Q(http_status__gte=400, http_status__lt=500)),
        pages_5xx=Count('id', filter=Q(http_status__gte=500, http_status__lt=600)),
    )

    total_backlinks = Domain.objects.aggregate(
        total=Sum('backlink_count')
    )['total'] or 0

    return JsonResponse({
        'total_domains': total_domains,
        'total_pages': page_agg['total_pages'],
        'pages_2xx': page_agg['pages_2xx'],
        'pages_4xx': page_agg['pages_4xx'],
        'pages_5xx': page_agg['pages_5xx'],
        'total_backlinks': total_backlinks,
    })
