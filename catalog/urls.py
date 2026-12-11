import pathlib

# I solemnly swear I'm not pasting this where I pasted the several preceding pastes!
# this is in locallibrary/catalog/urls.py which I *just* created
# the current file is definitely NOT locallibrary/locallibrary_config/urls.py!
_this_dir = pathlib.Path(__file__).resolve().parent
assert not (_this_dir / "settings.py").exists(), "catalog/urls.py should NOT have a sibling named settings.py"
assert (_this_dir / "models.py").exists(), "catalog/urls.py should have a sibling named models.py"

from django.urls import path
from . import views

urlpatterns = [
    path('', views.index, name='index'),
    path('search/', views.search, name='search'),
    path('shots/', views.ShotListView.as_view(), name='shot-list'),
    path('shots/new/', views.ShotCreateView.as_view(), name='shot-create'),
    path('shots/<int:pk>/', views.ShotDetailView.as_view(), name='shot-detail'),
    path('shots/<int:pk>/edit/', views.ShotUpdateView.as_view(), name='shot-update'),
    path('shots/<int:pk>/delete/', views.ShotDeleteView.as_view(), name='shot-delete'),
    path('shots/<int:pk>/analyze/', views.AnalyzeShotView.as_view(), name='shot-analyze'),
    path('shots/<int:pk>/references/<int:reference_pk>/remove/', views.RemoveReferenceView.as_view(), name='reference-remove'),
    path('references/<int:pixabay_id>/', views.ReferenceDetailView.as_view(), name='reference-detail'),
    path('references/<int:pixabay_id>/add/', views.AddReferenceView.as_view(), name='reference-add'),
    path('profile/', views.ProfileDetailView.as_view(), name='profile'),
    path('profile/edit/', views.ProfileUpdateView.as_view(), name='profile-update'),
]
