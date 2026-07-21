from django.urls import path

from . import views

app_name = 'subscribers'

urlpatterns = [
    path('', views.SubscriberListView.as_view(), name='list'),
    path('create/', views.SubscriberCreateView.as_view(), name='create'),

    # enforcement console — declared before the <int:pk> routes so these
    # literal paths are not swallowed by the detail pattern
    path('enforcement/', views.EnforcementConsoleView.as_view(),
         name='enforcement'),
    path('enforcement/policy/', views.set_enforcement_policy,
         name='enforcement-policy'),
    path('enforcement/shadow/', views.ShadowReportView.as_view(),
         name='shadow-report'),
    path('enforcement/batch/<int:pk>/',
         views.SuspensionBatchDetailView.as_view(), name='batch-detail'),
    path('enforcement/batch/<int:pk>/approve/',
         views.approve_suspension_batch, name='batch-approve'),
    path('enforcement/batch/<int:pk>/reject/',
         views.reject_suspension_batch, name='batch-reject'),

    path('<int:pk>/', views.SubscriberDetailView.as_view(), name='detail'),
    path('<int:pk>/edit/', views.SubscriberUpdateView.as_view(), name='update'),
    path('<int:pk>/delete/', views.SubscriberDeleteView.as_view(), name='delete'),
    path('<int:pk>/state/<str:to_state>/', views.change_state, name='change-state'),
]
