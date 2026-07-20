from django.urls import path

from . import views

app_name = 'network'

urlpatterns = [
    path('routers/', views.RouterListView.as_view(), name='routers'),
    path('routers/<int:pk>/', views.RouterDetailView.as_view(), name='router-detail'),
    path('routers/<int:pk>/test/', views.test_connection, name='router-test'),
    path('routers/<int:pk>/import/', views.import_report, name='router-import'),
    path('routers/<int:pk>/reconcile/', views.run_reconcile, name='router-reconcile'),
    path('jobs/failed/', views.DeadLetterView.as_view(), name='dead-letters'),
]
