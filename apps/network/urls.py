from django.urls import path

from . import views

app_name = 'network'

urlpatterns = [
    path('routers/', views.RouterListView.as_view(), name='routers'),
    path('routers/<int:pk>/', views.RouterDetailView.as_view(), name='router-detail'),
    path('routers/<int:pk>/test/', views.test_connection, name='router-test'),
    path('routers/<int:pk>/import/', views.import_report, name='router-import'),
    path('routers/<int:pk>/reconcile/', views.run_reconcile, name='router-reconcile'),
    path('routers/<int:pk>/dry-run/', views.set_dry_run, name='router-dry-run'),
    path('routers/<int:pk>/adopt/', views.adopt_objects, name='router-adopt'),
    path('routers/<int:pk>/unadopt/', views.unadopt_object, name='router-unadopt'),
    path('operations/', views.operations_panel, name='operations-panel'),
    path('jobs/failed/', views.DeadLetterView.as_view(), name='dead-letters'),
    path('subscribers/<int:pk>/reconnect-status/', views.reconnect_status,
         name='reconnect-status'),
]
